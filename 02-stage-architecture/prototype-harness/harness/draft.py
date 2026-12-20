"""Правка порядка и назначения новых позиций без повторного запуска оптимизатора."""
from collections import Counter
from itertools import groupby

from mcp_servers.schemas import Resource, Route, RoutingResult, Snapshot, Visit, VISIT_LIMIT
from .validation import Check, DEPOT_MIN, available_from, owners, reason, replay, validate

RESERVE_NAME = "Резерв М1 · последовательная вставка"
MAX_TRIALS = 300


def assignments(snapshot: Snapshot, plan: RoutingResult) -> dict[str, list[str]]:
    groups = {r.resource_id: [] for r in snapshot.payload.resources}
    orders = {o.position_id: o for o in snapshot.payload.orders}
    for trip in plan.routes:
        for visit in trip.visits:
            for key in visit.delivery_position_ids + visit.pickup_position_ids:
                if orders[key].location_id == visit.location_id:
                    groups[trip.resource_id].append(key)
    groups[""] = [u.position_id for u in plan.unassigned]
    return groups


def _schedule(snapshot: Snapshot, r: Resource, keys: list[str]) -> Route:
    data = snapshot.payload
    orders = {o.position_id: o for o in data.orders}
    load = [k for k in keys if orders[k].source == "sales"]
    unload = [k for k in keys if orders[k].source == "supply"]
    start = minute = available_from(data, r)
    nodes = data.matrix.node_ids
    depot = last = r.warehouse_id
    visits = []

    def stop(node, pickup, delivery, duration, earliest=0, city=True):
        nonlocal last, minute
        travel = data.matrix.time_min[nodes.index(last)][nodes.index(node)]
        arrival = max(minute + travel, earliest)
        minute = arrival + duration
        visits.append(Visit(location_id=node, arrival_min=arrival, departure_min=minute,
                            pickup_position_ids=pickup, delivery_position_ids=delivery, city_visit=city))
        last = node

    if load:
        stop(depot, load, [], DEPOT_MIN)
    for node, group in groupby(keys, key=lambda k: orders[k].location_id):
        batch = list(group)
        stop(node, [k for k in batch if k in unload], [k for k in batch if k in load],
             sum(orders[k].service_min for k in batch), max(orders[k].window.start_min for k in batch),
             any(orders[k].city_visit for k in batch))
    if unload:
        stop(depot, [], unload, DEPOT_MIN)
    # На этом шаге черновик может содержать нарушения. Все версии проходят validate.
    rec = replay(data, r.trip_id, visits, start, depot, r, Check())
    return Route(trip_id=r.trip_id, resource_id=r.resource_id, visits=visits, start_min=start,
                 cost_kopecks=r.fixed_cost_kopecks + rec["distance_m"] * r.per_meter_kopecks, **rec)


def rebuild(snapshot: Snapshot, base: RoutingResult | None, groups: dict[str, list[str]]) -> RoutingResult:
    data = snapshot.payload
    fixed = {k for t in data.existing_trips for k in t.position_ids}
    free = {o.position_id: o for o in data.orders if o.position_id not in fixed}
    resources = {r.resource_id: r for r in data.resources}
    keys = [k for group in groups.values() for k in group]
    if (set(groups) != set(resources) | {""} or len(keys) != len(free) or set(keys) != set(free)):
        raise ValueError("Каждая свободная позиция должна встретиться один раз")
    prior, added = Counter(), Counter()
    for trip in data.existing_trips:
        if trip.vehicle_id:
            for key in owners(trip):
                prior[key] += trip.city_visits
    routes = []
    for rid, r in sorted(resources.items()):
        if groups[rid]:
            trip = _schedule(snapshot, r, groups[rid])
            routes.append(trip)
            for key in owners(r):
                added[key] += trip.city_visits
    counts = [dict(resource_type=key[0], resource_id=key[1], prior=prior[key],
                   added=added[key], limit=VISIT_LIMIT) for key in sorted(prior.keys() | added.keys())]
    return RoutingResult(snapshot_id=data.snapshot_id, snapshot_sha256=snapshot.sha256,
                         snapshot_version=data.snapshot_version,
                         proposal_id=base.proposal_id if base else "H-" + snapshot.sha256[:32],
                         solver_version="Ручная правка" if base else RESERVE_NAME, status="ok", routes=routes,
                         existing_assigned_ids=sorted(fixed), counters=counts,
                         total_cost_kopecks=sum(t.cost_kopecks for t in [*data.existing_trips, *routes]),
                         new_empty_m=sum(s.distance_m for t in routes for s in t.segments if not s.load_kg),
                         unassigned=[reason(data, free[k]) for k in sorted(groups[""])],
                         proven_criteria=0, search_limit="none")


def insert_locally(snapshot: Snapshot) -> tuple[RoutingResult, int, bool]:
    """М1. Вставлять по сроку окна, для каждой позиции выбирать наименьшую доплату."""
    data = snapshot.payload
    fixed = {k for t in data.existing_trips for k in t.position_ids}
    free = sorted((o for o in data.orders if o.position_id not in fixed),
                  key=lambda o: (o.window.end_min, o.window.start_min, o.position_id))
    groups = {r.resource_id: [] for r in data.resources}
    groups[""] = [o.position_id for o in free]
    current = rebuild(snapshot, None, groups)
    trials = 0
    for order in free:
        if reason(data, order)["reason_code"] != "NOT_ASSIGNED":
            continue
        key = order.position_id
        best = None
        for rid in sorted(k for k in groups if k):
            route = groups[rid]
            for index in range(len(route) + 1):
                if trials >= MAX_TRIALS:
                    return current, trials, True
                trials += 1
                trial = {**groups, rid: route[:index] + [key] + route[index:],
                         "": [k for k in groups[""] if k != key]}
                try:
                    candidate = rebuild(snapshot, None, trial)
                except ValueError:
                    # Например, обслуживание вышло за границы суток.
                    continue
                if not validate(snapshot, candidate).valid:
                    continue
                rank = (candidate.total_cost_kopecks, rid, index)
                if best is None or rank < best[0]:
                    best = (rank, trial, candidate)
        if best:
            _, groups, current = best
    return current, trials, False
