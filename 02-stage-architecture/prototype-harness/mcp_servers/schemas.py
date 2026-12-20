"""Strict tool contracts and typed calculation facts (A2.8, manifest 1.1.0)."""
from __future__ import annotations

import hashlib
import json
from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

ASCII_ID = Annotated[str, StringConstraints(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")]
ID = Annotated[str, StringConstraints(min_length=1, max_length=64, pattern=r"^[\w-]+$")]
PositionID = Annotated[str, StringConstraints(max_length=84, pattern=r"^(supply|sales)-[\w-]+-[0-9]+$")]
Day = Annotated[str, StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}$")]
Hash = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
Version = Annotated[int, Field(ge=1, le=2147483647)]
Minute = Annotated[int, Field(ge=0, le=1440)]
Quantity = Annotated[int, Field(ge=0, le=10_000_000)]
Positive = Annotated[int, Field(ge=1, le=10_000_000)]
Money = Annotated[int, Field(ge=0, le=10**14)]
Equipment = Literal["liftgate", "refrigerator"]
CargoGroup = Literal["general", "chilled", "frozen"]
Reason = Literal["MAX_CAPACITY_EXCEEDED", "NO_COMPATIBLE_RESOURCE", "NOT_ASSIGNED"]
VISIT_LIMIT = 14
MAX_ORDERS = 100
MAX_RESOURCES = 32
MAX_NODES = 128
RULE_VERSION = "P1-1.2.1"


class StrictModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


def valid_day(value: str) -> str:
    date.fromisoformat(value)
    return value


class SnapshotGetInput(StrictModel):
    planning_date: Day
    scope: ASCII_ID
    snapshot_version: Version

    _date = field_validator("planning_date")(valid_day)


class GeocodeInput(StrictModel):
    address: Annotated[str, StringConstraints(min_length=1, max_length=256, pattern=r"\S")]
    locality: Annotated[str, StringConstraints(min_length=1, max_length=100, pattern=r"\S")]


class RoutingSolveInput(StrictModel):
    snapshot_id: ASCII_ID
    mode: Literal["initial", "replan"]
    incident_id: ASCII_ID | None = None

    @model_validator(mode="before")
    @classmethod
    def incident_rule(cls, data):
        if isinstance(data, dict):
            if data.get("mode") == "initial" and "incident_id" in data:
                raise ValueError("incident_id forbidden in initial")
            if data.get("mode") == "replan" and data.get("incident_id") is None:
                raise ValueError("incident_id required in replan")
        return data


class Period(StrictModel):
    date_from: Day
    date_to: Day

    _dates = field_validator("date_from", "date_to")(valid_day)

    @model_validator(mode="after")
    def ordered(self):
        if self.date_from > self.date_to:
            raise ValueError("date_from > date_to")
        return self


class SettlementsReadInput(StrictModel):
    carrier_id: ASCII_ID
    period: Period


INPUT_MODELS = {
    "planning_snapshot_get": SnapshotGetInput,
    "geocode_address": GeocodeInput,
    "routing_solve": RoutingSolveInput,
    "settlements_read": SettlementsReadInput,
}


class Window(StrictModel):
    start_min: Minute
    end_min: Minute

    @model_validator(mode="after")
    def ordered(self):
        if self.start_min > self.end_min:
            raise ValueError("invalid time window")
        return self


class Temperature(StrictModel):
    min_c: Annotated[int, Field(ge=-60, le=60)]
    max_c: Annotated[int, Field(ge=-60, le=60)]

    @model_validator(mode="after")
    def ordered(self):
        if self.min_c > self.max_c:
            raise ValueError("invalid temperature")
        return self


class Dimensions(StrictModel):
    length_mm: Positive
    width_mm: Positive
    height_mm: Positive


class Order(StrictModel):
    order_id: ID
    source: Literal["supply", "sales"]
    line_no: Positive
    file_name: Literal["supply_orders.xlsx", "sales_orders.xlsx"]
    sheet: Literal["Orders"]
    excel_row: Positive
    warehouse_id: ID
    location_id: ID
    mass_kg: Positive
    volume_l: Positive
    dimensions: Dimensions
    temperature: Temperature
    cargo_group: CargoGroup
    equipment: Annotated[list[Equipment], Field(max_length=2)]
    window: Window
    service_min: Annotated[int, Field(ge=0, le=180)]
    indivisible: Literal[True] = True
    city_visit: bool = True

    @model_validator(mode="after")
    def source_file(self):
        if self.file_name != f"{self.source}_orders.xlsx":
            raise ValueError("source/file mismatch")
        if self.location_id == self.warehouse_id:
            raise ValueError("counterparty must differ from warehouse")
        if len(set(self.equipment)) != len(self.equipment):
            raise ValueError("duplicate equipment")
        return self


    @property
    def position_id(self) -> str:
        return f"{self.source}-{self.order_id}-{self.line_no}"


class Resource(StrictModel):
    """Own vehicle/driver pairing or one agreed carrier trip (not a carrier fleet)."""
    resource_id: ID
    trip_id: ID
    kind: Literal["own", "carrier"]
    vehicle_id: ID | None = None
    driver_id: ID | None = None
    carrier_id: ASCII_ID | None = None
    warehouse_id: ID
    availability: Window
    capacity_kg: Positive
    capacity_l: Positive
    max_dimensions: Dimensions
    temperature_c: Annotated[int, Field(ge=-60, le=60)]
    equipment: Annotated[list[Equipment], Field(max_length=2)]
    allowed_cargo_group: CargoGroup
    fixed_cost_kopecks: Annotated[int, Field(ge=0, le=10**9)]
    per_meter_kopecks: Annotated[int, Field(ge=0, le=10_000)]

    @model_validator(mode="after")
    def identifiers(self):
        if self.kind == "own":
            if not self.vehicle_id or not self.driver_id or self.carrier_id is not None:
                raise ValueError("own resource requires vehicle and driver only")
        elif not self.carrier_id or self.vehicle_id is not None or self.driver_id is not None:
            raise ValueError("carrier needs carrier ID, never internal vehicle/driver")
        return self


class Visit(StrictModel):
    location_id: ID
    arrival_min: Minute
    departure_min: Minute
    pickup_position_ids: Annotated[list[PositionID], Field(max_length=MAX_ORDERS)]
    delivery_position_ids: Annotated[list[PositionID], Field(max_length=MAX_ORDERS)]
    city_visit: bool = True

    @model_validator(mode="after")
    def valid_visit(self):
        ids = self.pickup_position_ids + self.delivery_position_ids
        if not ids or len(ids) != len(set(ids)) or self.arrival_min > self.departure_min:
            raise ValueError("invalid visit")
        return self


class Segment(StrictModel):
    from_location_id: ID
    to_location_id: ID
    distance_m: Quantity
    duration_min: Quantity
    load_kg: Quantity
    load_l: Quantity
    loaded_position_ids: Annotated[list[PositionID], Field(max_length=MAX_ORDERS)]


class Route(StrictModel):
    trip_id: ID
    resource_id: ID
    visits: Annotated[list[Visit], Field(min_length=1, max_length=2 * MAX_ORDERS + 2)]
    segments: Annotated[list[Segment], Field(max_length=2 * MAX_ORDERS + 2)]
    distance_m: Annotated[int, Field(ge=0, le=2_100_000_000)]
    duration_min: Quantity
    start_min: Minute
    end_min: Minute
    cost_kopecks: Money
    city_visits: Quantity
    peak_mass_kg: Quantity
    peak_volume_l: Quantity


class ExistingTrip(StrictModel):
    trip_id: ID
    status: Literal["completed", "planned"]
    vehicle_id: ID | None = None
    driver_id: ID | None = None
    carrier_id: ASCII_ID | None = None
    position_ids: Annotated[list[PositionID], Field(max_length=MAX_ORDERS)]
    city_visits: Annotated[int, Field(ge=0, le=VISIT_LIMIT)]
    visits: Annotated[list[Visit], Field(min_length=1, max_length=2 * MAX_ORDERS + 2)]
    start_min: Minute
    end_min: Minute
    cost_kopecks: Money
    peak_mass_kg: Quantity
    peak_volume_l: Quantity

    @model_validator(mode="after")
    def valid_trip(self):
        if self.start_min > self.end_min or len(set(self.position_ids)) != len(self.position_ids):
            raise ValueError("invalid existing trip")
        if self.city_visits != sum(visit.city_visit for visit in self.visits):
            raise ValueError("existing city count does not match visits")
        pickup = [i for visit in self.visits for i in visit.pickup_position_ids]
        delivery = [i for visit in self.visits for i in visit.delivery_position_ids]
        if sorted(pickup) != sorted(self.position_ids) or sorted(delivery) != sorted(self.position_ids):
            raise ValueError("existing order/visit mismatch")
        if any(v.arrival_min < self.start_min or v.departure_min > self.end_min for v in self.visits):
            raise ValueError("existing visit outside trip")
        if any(a.departure_min > b.arrival_min for a, b in zip(self.visits, self.visits[1:])):
            raise ValueError("existing visits out of order")
        if self.carrier_id is None:
            if not self.vehicle_id or not self.driver_id:
                raise ValueError("missing own identifiers")
        elif self.vehicle_id is not None or self.driver_id is not None:
            raise ValueError("carrier trip has internal identifiers")
        return self


class Matrix(StrictModel):
    version: ID
    node_ids: Annotated[list[ID], Field(min_length=1, max_length=MAX_NODES)]
    distance_m: Annotated[list[list[Quantity]], Field(min_length=1, max_length=MAX_NODES)]
    time_min: Annotated[list[list[Minute]], Field(min_length=1, max_length=MAX_NODES)]

    @model_validator(mode="after")
    def shape(self):
        n = len(self.node_ids)
        if len(set(self.node_ids)) != n:
            raise ValueError("duplicate matrix nodes")
        for matrix in (self.distance_m, self.time_min):
            if len(matrix) != n or any(len(row) != n or row[i] != 0 for i, row in enumerate(matrix)):
                raise ValueError("matrix must be square with zero diagonal")
        return self


class SnapshotPayload(StrictModel):
    schema_version: Literal[1] = 1
    snapshot_id: ASCII_ID
    snapshot_version: Version
    planning_date: Day
    scope: ASCII_ID
    rules_version: Literal["P1-1.2.1"] = RULE_VERSION
    tariff_version: ID
    orders: Annotated[list[Order], Field(max_length=MAX_ORDERS)]
    resources: Annotated[list[Resource], Field(min_length=1, max_length=MAX_RESOURCES)]
    existing_trips: Annotated[list[ExistingTrip], Field(max_length=MAX_ORDERS)]
    matrix: Matrix
    ready_to_solve: bool = True

    _date = field_validator("planning_date")(valid_day)

    @model_validator(mode="after")
    def references(self):
        orders = {o.position_id: o for o in self.orders}
        nodes = set(self.matrix.node_ids)
        if len(orders) != len(self.orders):
            raise ValueError("duplicate order position")
        reserved = [i for t in self.existing_trips for i in t.position_ids]
        if len(set(reserved)) != len(reserved) or not set(reserved) <= orders.keys():
            raise ValueError("invalid existing order assignments")
        resource_ids = [r.resource_id for r in self.resources]
        trip_ids = [r.trip_id for r in self.resources] + [t.trip_id for t in self.existing_trips]
        if len(set(resource_ids)) != len(resource_ids) or len(set(trip_ids)) != len(trip_ids):
            raise ValueError("duplicate resource or trip")
        for o in self.orders:
            if {o.location_id, o.warehouse_id} - nodes:
                raise ValueError("order missing matrix node")
        for trip in self.existing_trips:
            for visit in trip.visits:
                if visit.location_id not in nodes:
                    raise ValueError("existing visit missing matrix node")
                for order_id in visit.pickup_position_ids:
                    order = orders[order_id]
                    expected = order.location_id if order.source == "supply" else order.warehouse_id
                    if visit.location_id != expected:
                        raise ValueError("existing pickup location mismatch")
                for order_id in visit.delivery_position_ids:
                    order = orders[order_id]
                    expected = order.warehouse_id if order.source == "supply" else order.location_id
                    if visit.location_id != expected:
                        raise ValueError("existing delivery location mismatch")
        for r in self.resources:
            if r.warehouse_id not in nodes:
                raise ValueError("resource missing matrix node")
        return self


def canonical_json(model: BaseModel | dict) -> bytes:
    obj = model.model_dump(mode="json") if isinstance(model, BaseModel) else model
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


class Snapshot(StrictModel):
    payload: SnapshotPayload
    sha256: Hash

    @model_validator(mode="after")
    def verify_hash(self):
        if hashlib.sha256(canonical_json(self.payload)).hexdigest() != self.sha256:
            raise ValueError("snapshot hash mismatch")
        return self


class Candidate(StrictModel):
    location_id: ID
    display_address: Annotated[str, StringConstraints(min_length=1, max_length=256)]
    latitude_e6: Annotated[int, Field(ge=-90_000_000, le=90_000_000)]
    longitude_e6: Annotated[int, Field(ge=-180_000_000, le=180_000_000)]
    accuracy_m: Positive
    source: Literal["synthetic_fixture"]
    checked_date: Day

    _date = field_validator("checked_date")(valid_day)


class GeocodeResult(StrictModel):
    status: Literal["unique", "ambiguous", "unknown"]
    candidates: Annotated[list[Candidate], Field(max_length=10)]

    @model_validator(mode="after")
    def count(self):
        n = len(self.candidates)
        if self.status != ("unknown" if n == 0 else "unique" if n == 1 else "ambiguous"):
            raise ValueError("status/candidates mismatch")
        return self


class GeocodeEntry(StrictModel):
    address: Annotated[str, StringConstraints(min_length=1, max_length=256)]
    locality: Annotated[str, StringConstraints(min_length=1, max_length=100)]
    candidates: Annotated[list[Candidate], Field(min_length=1, max_length=10)]


class FleetFixture(StrictModel):
    planning_date: Day
    scope: ASCII_ID
    tariff_version: ID
    resources: Annotated[list[Resource], Field(min_length=1, max_length=MAX_RESOURCES)]
    existing_trips: Annotated[list[ExistingTrip], Field(max_length=MAX_ORDERS)]
    matrix: Matrix
    geocodes: Annotated[list[GeocodeEntry], Field(max_length=MAX_NODES)]

    _date = field_validator("planning_date")(valid_day)


class Unassigned(StrictModel):
    position_id: PositionID
    reason_code: Reason
    measured_kg: Quantity | None = None
    limit_kg: Quantity | None = None


class Counter(StrictModel):
    resource_type: Literal["vehicle", "driver", "carrier_trip"]
    resource_id: ID
    prior: Quantity
    added: Quantity
    limit: Literal[14] = VISIT_LIMIT


class RoutingResult(StrictModel):
    snapshot_id: ASCII_ID
    snapshot_version: Version
    snapshot_sha256: Hash
    proposal_id: ASCII_ID
    solver_version: Annotated[str, StringConstraints(min_length=1, max_length=80)]
    status: Literal["ok", "invalid_input", "no_feasible_solution", "timeout"]
    routes: Annotated[list[Route], Field(max_length=MAX_RESOURCES)]
    existing_assigned_ids: Annotated[list[PositionID], Field(max_length=MAX_ORDERS)]
    unassigned: Annotated[list[Unassigned], Field(max_length=MAX_ORDERS)]
    counters: Annotated[list[Counter], Field(max_length=MAX_RESOURCES * 3)]
    total_cost_kopecks: Money
    new_empty_m: Annotated[int, Field(ge=0)]
    proven_criteria: Annotated[int, Field(ge=0, le=3)]
    search_limit: Literal["none", "deterministic", "wall_time"]


OUTPUT_MODELS = {
    "planning_snapshot_get": Snapshot,
    "geocode_address": GeocodeResult,
    "routing_solve": RoutingResult,
}
