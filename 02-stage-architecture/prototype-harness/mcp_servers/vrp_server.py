"""Real, bounded VRP with integer load dimensions and time windows.

A new resource represents one candidate warehouse-based trip. Outbound cargo is
loaded at that warehouse, inbound cargo is unloaded there. A prior trip is never
reoptimized. Consecutive orders at one location form a single physical visit.
The independent M2 check is intentionally not implemented in this module.
"""
from __future__ import annotations

import multiprocessing as mp
import threading
import time
from pathlib import Path
from uuid import uuid4
from tempfile import TemporaryDirectory
from collections import defaultdict

from .schemas import (
    VISIT_LIMIT, Counter, Order, Resource, Route, RoutingResult, RoutingSolveInput,
    Segment, Snapshot, SnapshotPayload, Unassigned, Visit, canonical_json,
)
from .security import Session, ToolError
from .snapshot_server import SnapshotStore

INNER_SECONDS = 10
OUTER_SECONDS = 12
SEED = 42
DEPOT_SERVICE_MIN = 10
DETERMINISTIC_BUDGET = 1.0
_CALCULATION_LOCK = threading.Lock()
MAX_RESULT_BYTES = 2 * 1024 * 1024


def previous_counts(payload: SnapshotPayload) -> tuple[dict[str, int], dict[str, int]]:
    vehicles: dict[str, int] = defaultdict(int)
    drivers: dict[str, int] = defaultdict(int)
    for trip in payload.existing_trips:
        if trip.vehicle_id is not None:
            vehicles[trip.vehicle_id] += trip.city_visits
        if trip.driver_id is not None:
            drivers[trip.driver_id] += trip.city_visits
    return dict(vehicles), dict(drivers)


def resource_start(payload: SnapshotPayload, resource: Resource) -> int:
    # Preserve prior/committed runs. Conservatively start after the last such run
    # sharing either own resource; never schedule over an existing run.
    ends = [t.end_min for t in payload.existing_trips
            if resource.kind == "own"
            and (t.vehicle_id == resource.vehicle_id or t.driver_id == resource.driver_id)]
    return max([resource.availability.start_min, *ends])


def compatible(order: Order, resource: Resource) -> bool:
    dims, limit = order.dimensions, resource.max_dimensions
    return (
        order.warehouse_id == resource.warehouse_id
        and order.mass_kg <= resource.capacity_kg
        and order.volume_l <= resource.capacity_l
        and dims.length_mm <= limit.length_mm
        and dims.width_mm <= limit.width_mm
        and dims.height_mm <= limit.height_mm
        and order.temperature.min_c <= resource.temperature_c <= order.temperature.max_c
        and order.cargo_group == resource.allowed_cargo_group
        and set(order.equipment) <= set(resource.equipment)
    )


def _result(snapshot: Snapshot, *, status: str, routes: list[Route] | None = None,
            unassigned: list[Unassigned] | None = None,
            proven: int = 0, limit: str = "none") -> RoutingResult:
    import ortools
    payload = snapshot.payload
    routes = routes or []
    vehicles, drivers = previous_counts(payload)
    resources = {r.resource_id: r for r in payload.resources}
    additional_v: dict[str, int] = defaultdict(int)
    additional_d: dict[str, int] = defaultdict(int)
    counters = []
    for route in routes:
        r = resources[route.resource_id]
        if r.kind == "own":
            additional_v[r.vehicle_id] += route.city_visits
            additional_d[r.driver_id] += route.city_visits
        else:
            counters.append(Counter(resource_type="carrier_trip", resource_id=r.trip_id,
                                    prior=0, added=route.city_visits))
    counters.extend(Counter(resource_type="vehicle", resource_id=i, prior=vehicles.get(i, 0), added=additional_v.get(i, 0))
                    for i in sorted(set(vehicles) | set(additional_v)))
    counters.extend(Counter(resource_type="driver", resource_id=i, prior=drivers.get(i, 0), added=additional_d.get(i, 0))
                    for i in sorted(set(drivers) | set(additional_d)))
    return RoutingResult(snapshot_id=payload.snapshot_id, snapshot_version=payload.snapshot_version,
                         snapshot_sha256=snapshot.sha256, proposal_id=f"P-{uuid4().hex}",
                         solver_version=f"Google OR-Tools CP-SAT {ortools.__version__}", status=status,
                         proven_criteria=proven, search_limit=limit,
                         new_empty_m=sum(seg.distance_m for r in routes for seg in r.segments if seg.load_kg == 0),
                         routes=sorted(routes, key=lambda route: route.trip_id),
                         existing_assigned_ids=sorted(i for t in payload.existing_trips for i in t.position_ids),
                         unassigned=sorted(unassigned or [], key=lambda item: item.position_id),
                         counters=sorted(counters, key=lambda c: (c.resource_type, c.resource_id)),
                         total_cost_kopecks=sum(t.cost_kopecks for t in payload.existing_trips) +
                         sum(r.cost_kopecks for r in routes))


def _build_route(payload: SnapshotPayload, resource: Resource, selected: list[tuple[Order, int]],
                 start_departure: int, end_arrival: int) -> Route:
    """Materialize solver assignments; M2 will recompute all these facts separately."""
    warehouse = resource.warehouse_id
    matrix = payload.matrix
    idx = {node: i for i, node in enumerate(matrix.node_ids)}
    outbound = sorted(o.position_id for o, _ in selected if o.source == "sales")
    inbound = sorted(o.position_id for o, _ in selected if o.source == "supply")
    orders = {o.position_id: o for o, _ in selected}
    visits = []
    if outbound:
        visits.append(Visit(location_id=warehouse, arrival_min=start_departure - DEPOT_SERVICE_MIN,
                            departure_min=start_departure, pickup_position_ids=outbound,
                            delivery_position_ids=[], city_visit=True))
    for o, arrival in selected:
        pickup = [o.position_id] if o.source == "supply" else []
        delivery = [o.position_id] if o.source == "sales" else []
        if visits and visits[-1].location_id == o.location_id:
            old = visits.pop()
            visits.append(Visit(location_id=o.location_id, arrival_min=old.arrival_min,
                                departure_min=arrival + o.service_min,
                                pickup_position_ids=old.pickup_position_ids + pickup,
                                delivery_position_ids=old.delivery_position_ids + delivery,
                                city_visit=old.city_visit or o.city_visit))
        else:
            visits.append(Visit(location_id=o.location_id, arrival_min=arrival,
                                departure_min=arrival + o.service_min, pickup_position_ids=pickup,
                                delivery_position_ids=delivery, city_visit=o.city_visit))
    if inbound:
        visits.append(Visit(location_id=warehouse, arrival_min=end_arrival,
                            departure_min=end_arrival + DEPOT_SERVICE_MIN,
                            pickup_position_ids=[], delivery_position_ids=inbound, city_visit=True))

    # From/to warehouse can be an empty movement, not an actual city visit.
    segments = []
    loaded: set[str] = set()
    previous = warehouse

    def append_segment(destination: str) -> None:
        if destination == previous:
            return
        i, j = idx[previous], idx[destination]
        segments.append(Segment(from_location_id=previous, to_location_id=destination,
                                distance_m=matrix.distance_m[i][j], duration_min=matrix.time_min[i][j],
                                load_kg=sum(orders[k].mass_kg for k in loaded),
                                load_l=sum(orders[k].volume_l for k in loaded),
                                loaded_position_ids=sorted(loaded)))

    for visit in visits:
        append_segment(visit.location_id)
        loaded.difference_update(visit.delivery_position_ids)
        loaded.update(visit.pickup_position_ids)
        previous = visit.location_id
    append_segment(warehouse)
    if loaded:
        raise ToolError("INVALID_OUTPUT")
    distance = sum(leg.distance_m for leg in segments)
    start = start_departure - (DEPOT_SERVICE_MIN if outbound else 0)
    end = end_arrival + (DEPOT_SERVICE_MIN if inbound else 0)
    return Route(trip_id=resource.trip_id, resource_id=resource.resource_id, visits=visits, segments=segments,
                 start_min=start, end_min=end, city_visits=sum(v.city_visit for v in visits),
                 distance_m=distance, duration_min=end - start,
                 peak_mass_kg=max((leg.load_kg for leg in segments), default=0),
                 peak_volume_l=max((leg.load_l for leg in segments), default=0),
                 cost_kopecks=resource.fixed_cost_kopecks + distance * resource.per_meter_kopecks)


def solve_snapshot(snapshot: Snapshot) -> RoutingResult:
    """Pure calculation. Invoke via routing_solve for production of demo results."""

    from ortools.sat.python import cp_model

    snapshot = Snapshot.model_validate_json(canonical_json(snapshot))
    data = snapshot.payload
    prior_v, prior_d = previous_counts(data)
    resources = sorted(data.resources, key=lambda r: r.resource_id)
    own = [r for r in resources if r.kind == "own"]
    if (not data.ready_to_solve
            or len({r.vehicle_id for r in own}) != len(own)
            or len({r.driver_id for r in own}) != len(own)
            or any(n > VISIT_LIMIT for n in [*prior_v.values(), *prior_d.values()])):
        return _result(snapshot, status="invalid_input")

    reserved = {i for t in data.existing_trips for i in t.position_ids}
    orders = sorted((o for o in data.orders if o.position_id not in reserved),
                    key=lambda o: o.position_id)
    if not orders:
        return _result(snapshot, status="ok", proven=3)
    by_location = defaultdict(set)
    for o in orders:
        by_location[o.location_id].add((o.source, o.city_visit, o.window.start_min, o.window.end_min))
    if any(len(flags) > 1 for flags in by_location.values()):
        return _result(snapshot, status="invalid_input")

    model = cp_model.CpModel()
    n, k = len(orders), len(resources)
    jobs, fleet = range(n), range(k)
    starts, ends = range(n, n + k), range(n + k, n + 2*k)
    nodes = range(n + 2*k)
    depots = [r.warehouse_id for r in resources]
    locations = [o.location_id for o in orders] + depots + depots
    matrix = data.matrix
    idx = [matrix.node_ids.index(loc) for loc in locations]
    eligible = [[v for v, r in enumerate(resources)
                 if compatible(o, r) and resource_start(data, r) <= r.availability.end_min]
                for o in orders]
    served = [model.new_bool_var(f"served_{i}") for i in jobs]
    assigned = {(i, v): model.new_bool_var(f"assign_{i}_{v}") for i in jobs for v in eligible[i]}
    vehicle = [model.new_int_var(0, k-1, f"vehicle_{i}") for i in nodes]
    clock = [model.new_int_var(0, 1440, f"time_{i}") for i in nodes]
    count = [model.new_int_var(0, VISIT_LIMIT, f"visits_{i}") for i in nodes]
    mass = [model.new_int_var(0, 10_000_000, f"kg_{i}") for i in nodes]
    volume = [model.new_int_var(0, 10_000_000, f"litres_{i}") for i in nodes]
    distance = [model.new_int_var(0, (n+1)*10_000_000, f"metres_{i}") for i in nodes]
    empty = [model.new_bool_var(f"empty_{i}") for i in nodes]
    for i in nodes:
        model.add(mass[i] == 0).only_enforce_if(empty[i])
        model.add(mass[i] >= 1).only_enforce_if(~empty[i])
    for i, order in enumerate(orders):
        model.add(sum(assigned[i,v] for v in eligible[i]) == served[i])
        model.add_linear_constraint(clock[i], order.window.start_min, order.window.end_min)
        for v in eligible[i]:
            model.add(vehicle[i] == v).only_enforce_if(assigned[i,v])
            model.add(mass[i] <= resources[v].capacity_kg).only_enforce_if(assigned[i,v])
            model.add(volume[i] <= resources[v].capacity_l).only_enforce_if(assigned[i,v])

    # Separate start/end depots are joined by virtual arcs into a single circuit.
    arcs = [(i, i, ~served[i]) for i in jobs]
    for v in fleet:
        arcs.append((ends[v], starts[(v+1) % k], model.new_constant(1)))
    edges = {}
    empty_metres = []
    def connect(i: int, j: int) -> None:
        edge = model.new_bool_var(f"edge_{i}_{j}")
        edges[i,j] = edge
        arcs.append((i, j, edge))
        d = matrix.distance_m[idx[i]][idx[j]]
        t = matrix.time_min[idx[i]][idx[j]] + (orders[i].service_min if i < n else 0)
        model.add(vehicle[i] == vehicle[j]).only_enforce_if(edge)
        model.add(clock[j] >= clock[i] + t).only_enforce_if(edge)
        model.add(distance[j] == distance[i] + d).only_enforce_if(edge)
        new_visit = int(j < n and orders[j].city_visit and locations[i] != locations[j])
        model.add(count[j] == count[i] + new_visit).only_enforce_if(edge)
        for load, field in ((mass, "mass_kg"), (volume, "volume_l")):
            delta = 0
            if j < n:
                delta = getattr(orders[j], field) * (1 if orders[j].source == "supply" else -1)
            model.add(load[j] == load[i] + delta).only_enforce_if(edge)
        if d:
            unloaded = model.new_bool_var(f"empty_arc_{i}_{j}")
            model.add_multiplication_equality(unloaded, [edge, empty[i]])
            empty_metres.append(d * unloaded)

    cost = []
    for v, r in enumerate(resources):
        first, last = starts[v], ends[v]
        connect(first, last)
        used = ~edges[first,last]
        model.add(vehicle[first] == v)
        model.add(vehicle[last] == v)
        model.add(distance[first] == 0)
        model.add(count[first] == 0)
        job_ids = [i for i in jobs if v in eligible[i]]
        for i in job_ids:
            connect(first, i)
            connect(i, last)
        warehouse_visits = []
        for node, source in ((first, "sales"), (last, "supply")):
            group = [i for i in job_ids if orders[i].source == source]
            has_cargo = model.new_bool_var(f"depot_{node}")
            model.add(sum(assigned[i,v] for i in group) >= 1).only_enforce_if(has_cargo)
            model.add(sum(assigned[i,v] for i in group) == 0).only_enforce_if(~has_cargo)
            warehouse_visits.append(has_cargo)
            for load, field, cap in ((mass, "mass_kg", r.capacity_kg), (volume, "volume_l", r.capacity_l)):
                model.add(load[node] == sum(assigned[i,v]*getattr(orders[i], field) for i in group))
                model.add(load[node] <= cap)
        visits = count[last] + sum(warehouse_visits)
        model.add(visits + prior_v.get(r.vehicle_id, 0) <= VISIT_LIMIT)
        model.add(visits + prior_d.get(r.driver_id, 0) <= VISIT_LIMIT)
        model.add(clock[first] >= resource_start(data,r) + DEPOT_SERVICE_MIN*warehouse_visits[0]).only_enforce_if(used)
        model.add(clock[last] + DEPOT_SERVICE_MIN*warehouse_visits[1] <= r.availability.end_min).only_enforce_if(used)
        cost.append(r.fixed_cost_kopecks*used + distance[last]*r.per_meter_kopecks)

    for i in jobs:
        for j in jobs:
            if i != j and set(eligible[i]).intersection(eligible[j]):
                connect(i, j)
    model.add_circuit(arcs)
    dropped = sum(o.mass_kg * (1-served[i]) for i,o in enumerate(orders))
    solution, proven, limit = _lexicographic(model, (dropped, sum(cost), sum(empty_metres)))
    if solution is None:
        return _result(snapshot, status="timeout" if limit != "none" else "no_feasible_solution", limit=limit)
    successor = {i:j for (i,j), edge in edges.items() if solution.value(edge)}
    routes = []
    for v, r in enumerate(resources):
        cursor = successor[starts[v]]
        sequence = []
        while cursor < n:
            sequence.append(orders[cursor])
            cursor = successor[cursor]
        if sequence:
            routes.append(_earliest_route(data, r, sequence))
    max_kg = max(r.capacity_kg for r in resources)
    unassigned = []
    for i, o in enumerate(orders):
        if solution.value(served[i]):
            continue
        if o.mass_kg > max_kg:
            unassigned.append(Unassigned(position_id=o.position_id, reason_code="MAX_CAPACITY_EXCEEDED",
                                         measured_kg=o.mass_kg, limit_kg=max_kg))
        else:
            code = "NOT_ASSIGNED" if eligible[i] else "NO_COMPATIBLE_RESOURCE"
            unassigned.append(Unassigned(position_id=o.position_id, reason_code=code))
    return _result(snapshot, status="ok", routes=routes, unassigned=unassigned, proven=proven, limit=limit)


def _earliest_route(data: SnapshotPayload, resource: Resource, sequence: list[Order]) -> Route:
    """Remove slack from a feasible sequence without changing any objective."""
    previous = resource.warehouse_id
    index = {node:i for i,node in enumerate(data.matrix.node_ids)}
    start = resource_start(data, resource)
    departure = start + DEPOT_SERVICE_MIN * any(o.source == "sales" for o in sequence)
    minute = departure
    visits = []
    for o in sequence:
        minute += data.matrix.time_min[index[previous]][index[o.location_id]]
        minute = max(minute, o.window.start_min)
        if minute > o.window.end_min:
            raise ToolError("INVALID_OUTPUT")
        visits.append((o, minute))
        minute += o.service_min
        previous = o.location_id
    minute += data.matrix.time_min[index[previous]][index[resource.warehouse_id]]
    route = _build_route(data, resource, visits, departure, minute)
    if route.end_min > resource.availability.end_min:
        raise ToolError("INVALID_OUTPUT")
    return route


def _lexicographic(model, objectives):
    """Fix only proven minima. Keep the last feasible assignment on interruption."""
    from ortools.sat.python import cp_model
    deadline = time.monotonic() + INNER_SECONDS
    best, proven = None, 0
    for objective in objectives:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return best, proven, "wall_time"
        model.minimize(objective)
        solver = cp_model.CpSolver()
        solver.parameters.random_seed = SEED
        solver.parameters.num_search_workers = 1
        solver.parameters.max_deterministic_time = DETERMINISTIC_BUDGET
        solver.parameters.max_time_in_seconds = remaining
        status = solver.solve(model)
        if status == cp_model.MODEL_INVALID:
            raise ToolError("INVALID_MODEL")
        if status == cp_model.INFEASIBLE:
            if best is not None:
                raise ToolError("INVALID_MODEL")
            return None, 0, "none"
        if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            best = solver
        if status != cp_model.OPTIMAL:
            limit = "wall_time" if time.monotonic() >= deadline else "deterministic"
            return best, proven, limit
        proven += 1
        model.add(objective == solver.value(objective))
    return best, proven, "none"


def _worker(snapshot_data: bytes, result_path: str) -> None:
    try:
        snapshot = Snapshot.model_validate_json(snapshot_data)
        result = solve_snapshot(snapshot)
        raw = canonical_json(result)
        if len(raw) > MAX_RESULT_BYTES:
            raise ValueError("output limit")
        Path(result_path).write_bytes(raw)
    except Exception:
        # Only a fixed code crosses the process boundary.
        Path(result_path).write_bytes(b'{"error":"SOLVER_FAILED"}')


def routing_solve(args: RoutingSolveInput, store: SnapshotStore, session: Session) -> RoutingResult:
    """P1 server boundary: 10 s internal, <=12 s external including spawn."""
    deadline = time.monotonic() + OUTER_SECONDS
    session.authorize("routing_solve")
    if args.mode != "initial":
        raise ToolError("ACCESS_DENIED")
    if not _CALCULATION_LOCK.acquire(blocking=False):
        raise ToolError("SOLVER_BUSY")
    process = None
    try:
        snapshot = store.for_solver(args.snapshot_id, session)
        if not snapshot.payload.ready_to_solve:
            return _result(snapshot, status="invalid_input")
        ctx = mp.get_context("spawn")
        with TemporaryDirectory(prefix="transport-solve-") as directory:
            result_path = Path(directory) / "result.json"
            process = ctx.Process(target=_worker, args=(canonical_json(snapshot), str(result_path)), daemon=True)
            process.start()
            # Do not block on a partial pipe message: wait for a complete process
            # exit, then read the bounded result from our private temp directory.
            process.join(timeout=max(0, deadline - time.monotonic() - 0.2))
            if process.is_alive():
                process.kill()
                process.join(timeout=0.15)
                return _result(snapshot, status="timeout", limit="wall_time")
            if process.exitcode != 0:
                raise ToolError("SOLVER_FAILED")
            try:
                if result_path.stat().st_size > MAX_RESULT_BYTES:
                    raise ValueError("output limit")
                result = RoutingResult.model_validate_json(result_path.read_bytes())
            except (ValueError, OSError):
                raise ToolError("SOLVER_FAILED") from None
        if (result.snapshot_id != args.snapshot_id or result.snapshot_sha256 != snapshot.sha256
                or result.snapshot_version != snapshot.payload.snapshot_version):
            raise ToolError("INVALID_OUTPUT")
        if time.monotonic() >= deadline:
            return _result(snapshot, status="timeout", limit="wall_time")
        session.authorize("routing_solve", scope=snapshot.payload.scope,
                          snapshot_id=args.snapshot_id, snapshot_sha256=snapshot.sha256)
        return result
    finally:
        if process is not None and process.pid is not None:
            if process.is_alive():
                process.kill()
                process.join(timeout=0.05)
            if not process.is_alive():
                process.close()
        _CALCULATION_LOCK.release()
