"""М2. Независимое воспроизведение операций по снимку, без вызовов решателя."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from hashlib import sha256

from mcp_servers.schemas import (
    VISIT_LIMIT, Order, Resource, RoutingResult, Snapshot, SnapshotPayload, Visit, canonical_json,
)

DEPOT_MIN = 10


@dataclass(frozen=True)
class Issue:
    code: str
    subject: str
    actual: str
    expected: str
    unit: str


@dataclass
class Check:
    issues: list[Issue] = field(default_factory=list)
    trips: dict[str, dict] = field(default_factory=dict)
    counters: list[dict] = field(default_factory=list)

    def require(self, ok: bool, code: str, subject: str, actual, expected, unit="") -> None:
        if not ok:
            self.issues.append(Issue(code, subject, str(actual), str(expected), unit))

    @property
    def valid(self) -> bool:
        return not self.issues

    def data(self) -> dict:
        return {"valid": self.valid, **asdict(self)}


def incompatibilities(o: Order, r: Resource) -> list[tuple]:
    pairs = [
        (o.warehouse_id == r.warehouse_id, "WAREHOUSE", o.warehouse_id, r.warehouse_id, ""),
        (o.cargo_group == r.allowed_cargo_group, "CARGO", o.cargo_group, r.allowed_cargo_group, ""),
        (o.temperature.min_c <= r.temperature_c <= o.temperature.max_c, "TEMPERATURE",
         r.temperature_c, f"{o.temperature.min_c}…{o.temperature.max_c}", "°C"),
        (o.mass_kg <= r.capacity_kg, "ITEM_MASS", o.mass_kg, r.capacity_kg, "кг"),
        (o.volume_l <= r.capacity_l, "ITEM_VOLUME", o.volume_l, r.capacity_l, "л"),
    ]
    for key in ("length_mm", "width_mm", "height_mm"):
        m, cap = getattr(o.dimensions, key), getattr(r.max_dimensions, key)
        pairs.append((m <= cap, key.upper(), m, cap, "мм"))
    for name in sorted(set(o.equipment) - set(r.equipment)):
        pairs.append((False, "EQUIPMENT", "нет", name, ""))
    return [row[1:] for row in pairs if not row[0]]


def owners(item) -> list[tuple[str, str]]:
    if item.carrier_id:
        return [("carrier_trip", item.trip_id)]
    return [("vehicle", item.vehicle_id), ("driver", item.driver_id)]


def available_from(data: SnapshotPayload, r: Resource) -> int:
    keys = set(owners(r))
    ends = [t.end_min for t in data.existing_trips if keys.intersection(owners(t))]
    return max([r.availability.start_min, *ends])


def reason(data: SnapshotPayload, o: Order) -> dict:
    limit = max(r.capacity_kg for r in data.resources)
    if o.mass_kg > limit:
        return dict(position_id=o.position_id, reason_code="MAX_CAPACITY_EXCEEDED",
                    measured_kg=o.mass_kg, limit_kg=limit)
    possible = any(not incompatibilities(o, r) and available_from(data, r) <= r.availability.end_min
                   for r in data.resources)
    return dict(position_id=o.position_id, reason_code="NOT_ASSIGNED" if possible else "NO_COMPATIBLE_RESOURCE",
                measured_kg=None, limit_kg=None)


def replay(data: SnapshotPayload, trip_id: str, visits: list[Visit], start: int, depot: str,
           resource: Resource | None, check: Check) -> dict:
    """Груз восстанавливается по операциям, время пути берётся из матрицы."""
    orders = {o.position_id: o for o in data.orders}
    matrix = data.matrix
    index = {node: i for i, node in enumerate(matrix.node_ids)}
    onboard, seen = set(), set()
    legs = []
    previous, minute, points = depot, start, 0
    require = check.require

    def travel(node: str):
        nonlocal minute, previous
        if previous == node:
            return
        i, j = index[previous], index[node]
        minutes = matrix.time_min[i][j]
        kg = sum(orders[k].mass_kg for k in onboard)
        litres = sum(orders[k].volume_l for k in onboard)
        label = f"{trip_id} · {previous} → {node}"
        if resource:
            require(kg <= resource.capacity_kg, "MASS", label, kg, resource.capacity_kg, "кг")
            require(litres <= resource.capacity_l, "VOLUME", label, litres, resource.capacity_l, "л")
        legs.append(dict(from_location_id=previous, to_location_id=node, distance_m=matrix.distance_m[i][j],
                         duration_min=minutes, load_kg=kg, load_l=litres, loaded_position_ids=sorted(onboard)))
        previous, minute = node, minute + minutes

    for n, visit in enumerate(visits):
        node = visit.location_id
        label = f"{trip_id} · {n + 1} · {node}"
        if node not in index:
            require(False, "NODE", label, node, "узел матрицы")
            continue
        repeated = n > 0 and visits[n-1].location_id == node
        require(not repeated, "MERGE_VISIT", label, "повтор", "один визит")
        travel(node)
        require(visit.arrival_min >= minute, "TRAVEL", label, visit.arrival_min, f"≥ {minute}", "мин")
        minute = visit.arrival_min
        warehouse = node == depot
        city = warehouse
        for pickup, ids in ((False, visit.delivery_position_ids), (True, visit.pickup_position_ids)):
            for key in ids:
                item = f"{label} · {key}"
                if key not in orders:
                    require(False, "UNKNOWN", item, key, "позиция снимка")
                    continue
                o = orders[key]
                at_depot = pickup == (o.source == "sales")
                expected = o.warehouse_id if at_depot else o.location_id
                require(node == expected, "LOCATION", item, node, expected)
                if at_depot:
                    target = 0 if pickup else len(visits)-1
                    require(n == target, "DEPOT_ORDER", item, n + 1, target + 1)
                else:
                    city |= o.city_visit
                    w = o.window
                    require(w.start_min <= minute <= w.end_min, "WINDOW", item, minute,
                            f"{w.start_min}…{w.end_min}", "мин")
                    minute += o.service_min
                if pickup:
                    require(key not in seen, "DUPLICATE", item, "повтор", "одна погрузка")
                    seen.add(key)
                    onboard.add(key)
                    if resource:
                        for error in incompatibilities(o, resource):
                            require(False, error[0], item, *error[1:])
                else:
                    require(key in onboard, "PRECEDENCE", item, "нет на борту", "после погрузки")
                    onboard.discard(key)
        if warehouse:
            minute += DEPOT_MIN
        require(visit.departure_min >= minute, "SERVICE", label, visit.departure_min, f"≥ {minute}", "мин")
        minute = visit.departure_min
        require(visit.city_visit == city, "CITY_FLAG", label, visit.city_visit, city)
        points += int(city and not repeated)
    travel(depot)
    require(not onboard, "UNDELIVERED", trip_id, sorted(onboard), "пустой кузов")
    return dict(segments=legs, city_visits=points, end_min=minute,
                duration_min=minute-start, distance_m=sum(x["distance_m"] for x in legs),
                peak_mass_kg=max((x["load_kg"] for x in legs), default=0),
                peak_volume_l=max((x["load_l"] for x in legs), default=0))


def validate(snapshot: Snapshot, result: RoutingResult) -> Check:
    data = snapshot.payload
    check = Check()
    require = check.require
    linked = (data.scope == "P1" and data.ready_to_solve and result.status == "ok"
              and sha256(canonical_json(data)).hexdigest() == snapshot.sha256 == result.snapshot_sha256
              and (data.snapshot_id, data.snapshot_version) == (result.snapshot_id, result.snapshot_version))
    require(linked, "SNAPSHOT", data.snapshot_id, result.snapshot_id, "актуальный снимок P1")
    orders = {o.position_id: o for o in data.orders}
    resources = {r.resource_id: r for r in data.resources}
    before, added, assigned = Counter(), Counter(), Counter()
    occupied = defaultdict(list)
    used = set()
    cost = empty = 0

    def reserve(t, keys, count, totals):
        for key in keys:
            for start, end, other in occupied[key]:
                require(t.start_min >= end or t.end_min <= start, "OVERLAP", f"{key[1]} · {t.trip_id}",
                        f"{t.start_min}–{t.end_min}", f"вне {other} {start}–{end}", "мин")
            occupied[key].append((t.start_min, t.end_min, t.trip_id))
            totals[key] += count

    for t in data.existing_trips:
        # Уже закреплённый рейс сохраняет свой тариф и собственное время.
        depot = orders[t.position_ids[0]].warehouse_id
        resource = next((r for r in data.resources if t.vehicle_id and r.vehicle_id == t.vehicle_id), None)
        rec = replay(data, t.trip_id, t.visits, t.start_min, depot, resource, check)
        require(rec["end_min"] <= t.end_min, "PRIOR_TIME", t.trip_id, rec["end_min"], t.end_min, "мин")
        for key in ("peak_mass_kg", "peak_volume_l", "city_visits"):
            require(rec[key] == getattr(t, key), key.upper(), t.trip_id, getattr(t, key), rec[key])
        check.trips[t.trip_id] = rec
        reserve(t, owners(t), rec["city_visits"], before)
        require(rec["city_visits"] <= VISIT_LIMIT, "VISITS", t.trip_id, rec["city_visits"], VISIT_LIMIT, "точек")
        cost += t.cost_kopecks
        assigned.update(t.position_ids)
    require(sorted(assigned) == sorted(result.existing_assigned_ids), "RESERVED", "Ранее назначены",
            sorted(result.existing_assigned_ids), sorted(assigned))

    for t in result.routes:
        r = resources.get(t.resource_id)
        if not r or t.trip_id != r.trip_id or t.resource_id in used:
            require(False, "RESOURCE", t.trip_id, t.resource_id, "один согласованный рейс ресурса")
            continue
        used.add(t.resource_id)
        lo, hi = available_from(data, r), r.availability.end_min
        require(lo <= t.start_min <= t.end_min <= hi, "AVAILABILITY", t.trip_id,
                f"{t.start_min}–{t.end_min}", f"{lo}–{hi}", "мин")
        rec = replay(data, t.trip_id, t.visits, t.start_min, r.warehouse_id, r, check)
        rec["cost_kopecks"] = r.fixed_cost_kopecks + rec["distance_m"] * r.per_meter_kopecks
        check.trips[t.trip_id] = rec
        for key, value in rec.items():
            if key != "segments":
                require(value == getattr(t, key), key.upper(), t.trip_id, getattr(t, key), value)
        legs = rec["segments"]
        require(len(t.segments) == len(legs), "LEG_COUNT", t.trip_id, len(t.segments), len(legs))
        for i, (segment, actual) in enumerate(zip(t.segments, legs), 1):
            for key, value in actual.items():
                require(value == getattr(segment, key), "LEG_" + key.upper(), f"{t.trip_id} · участок {i}",
                        getattr(segment, key), value)
        reserve(t, owners(r), rec["city_visits"], added)
        for v in t.visits:
            assigned.update(v.pickup_position_ids)
        cost += rec["cost_kopecks"]
        empty += sum(s["distance_m"] for s in legs if not s["load_kg"])

    for item in result.unassigned:
        key = item.position_id
        assigned[key] += 1
        if key in orders:
            expected = reason(data, orders[key])
            require(item.model_dump() == expected, "REASON", key, item.reason_code, expected["reason_code"])
    for key in sorted(set(orders) | set(assigned)):
        require(key in orders and assigned[key] == 1, "COVERAGE", key, assigned[key], "1 статус на позицию")
    for key in sorted(before.keys() | added.keys()):
        kind, name = key
        total = before[key] + added[key]
        require(total <= VISIT_LIMIT, "VISITS", f"{kind} · {name}", total, VISIT_LIMIT, "точек")
        check.counters.append(dict(resource_type=kind, resource_id=name, prior=before[key], added=added[key],
                                   limit=VISIT_LIMIT))
    # В контракте решателя ранее закреплённые рейсы ТК не входят в новые счётчики.
    current = [x for x in check.counters if x["resource_type"] != "carrier_trip" or not x["prior"]]
    require([c.model_dump() for c in result.counters] == current, "COUNTERS", "Визиты", "итог решателя", "пересчёт М2")
    require(cost == result.total_cost_kopecks, "TOTAL_COST", "День", result.total_cost_kopecks, cost, "коп.")
    require(empty == result.new_empty_m, "EMPTY_DISTANCE", "Новые рейсы", result.new_empty_m, empty, "м")
    return check
