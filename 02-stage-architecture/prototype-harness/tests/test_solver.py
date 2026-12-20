"""Только расчётный компонент. Условия заданы вручную, без LLM и М2."""
from pathlib import Path
import json

import pytest
from openpyxl import load_workbook
from pydantic import ValidationError

from data.generate_sample_data import SALES, fleet_fixture, generate_sample_data
from mcp_servers.schemas import (
    Dimensions, FleetFixture, Order, SettlementsReadInput, SnapshotPayload,
    Temperature, Window,
)
from mcp_servers.security import Session, ToolError, issue_context
from mcp_servers.snapshot_server import make_snapshot
from mcp_servers.vrp_server import solve_snapshot

FLEET = FleetFixture.model_validate(fleet_fixture())
OWN, CARRIER = FLEET.resources


def order(number, node, kg, *, source="sales", line=1):
    return Order(order_id=f"З-{number:02d}", source=source, line_no=line,
                 file_name=f"{source}_orders.xlsx", sheet="Orders", excel_row=10+number,
                 warehouse_id="WH-01", location_id=node, mass_kg=kg, volume_l=1000,
                 dimensions=Dimensions(length_mm=1000, width_mm=800, height_mm=900),
                 temperature=Temperature(min_c=2, max_c=6), cargo_group="chilled",
                 equipment=[], window=Window(start_min=420, end_min=990), service_min=5)


def case(orders, resources=(OWN,), previous=()):
    return make_snapshot(SnapshotPayload(
        snapshot_id="S-108", snapshot_version=3, scope="P1", planning_date=FLEET.planning_date,
        tariff_version=FLEET.tariff_version, resources=list(resources), orders=orders,
        existing_trips=list(previous), matrix=FLEET.matrix))


def demo():
    # Ручные решения менеджера для контрольного примера. Здесь нет извлечения из текста.
    rows = [order(i, f"K{i}", 300, source="supply").model_copy(
        update={"window": Window(start_min=420, end_min=660)}) for i in range(1, 8)]
    for i, (node, kg, litres, length, start, end, _, _) in enumerate(SALES[:-1], 8):
        rows.append(order(i, node, kg).model_copy(update={
            "excel_row": i+3, "volume_l": litres,
            "dimensions": Dimensions(length_mm=length, width_mm=800, height_mm=900),
            "equipment": ["liftgate"] if i == 8 else [],
            "window": Window(start_min=start, end_min=720 if i == 8 else end),
        }))
    return case(rows, FLEET.resources, FLEET.existing_trips)


def test_mass_precedes_order_count():
    resource = OWN.model_copy(update={"capacity_kg": 1000})
    data = case([order(1,"A",1000), order(2,"B",400), order(3,"C",400)], [resource])
    result = solve_snapshot(data)
    assert result.proven_criteria == 3
    assert result.routes[0].peak_mass_kg == 1000
    assert {o.position_id for o in result.unassigned} == {"sales-З-02-1", "sales-З-03-1"}


def test_cost_then_empty_distance():
    data = case([order(1,"A",700)], [OWN, CARRIER])
    assert solve_snapshot(data).routes[0].resource_id == OWN.resource_id
    # При одинаковой цене и массе последняя доставка должна быть ближе к складу.
    free_km = OWN.model_copy(update={"per_meter_kopecks": 0})
    result = solve_snapshot(case([order(1,"A",700), order(2,"C",300)], [free_km]))
    assert result.new_empty_m == 2000
    assert result.routes[0].visits[-1].location_id == "A"


def test_positions_and_merged_visit():
    rows = [order(1,"A",700), order(1,"A",200,line=2)]
    result = solve_snapshot(case(rows))
    assert result.routes[0].city_visits == 2
    assert result.routes[0].peak_mass_kg == 900
    with pytest.raises(ValidationError):
        case([rows[0], rows[0]])


@pytest.mark.parametrize("kg,ok", [(3000,True), (3001,False)])
def test_capacity(kg,ok):
    result = solve_snapshot(case([order(1,"A",kg)]))
    assert bool(result.routes) is ok
    if not ok:
        assert result.unassigned[0].reason_code == "MAX_CAPACITY_EXCEEDED"


@pytest.mark.parametrize("keep", ["both","vehicle","driver"])
@pytest.mark.parametrize("new,skipped", [(5,0),(6,1)])
def test_visits_per_resource(keep,new,skipped):
    old = [order(i,f"K{i}",300,source="supply") for i in range(1,8)]
    rows = old + [order(i,node,100) for i,node in enumerate("ABCDEF"[:new],8)]
    r = OWN.model_copy(update={"driver_id": "V-02"} if keep == "vehicle" else
                       {"vehicle_id": "T-02"} if keep == "driver" else {})
    result = solve_snapshot(case(rows,[r],FLEET.existing_trips))
    assert len(result.unassigned) == skipped
    assert result.routes[0].city_visits == 6
    assert max(c.prior + c.added for c in result.counters) == 14


def test_supply_pickup_and_sales_delivery():
    data = case([order(1,"A",2500),order(1,"B",2000,source="supply")])
    route = solve_snapshot(data).routes[0]
    assert [leg.load_kg for leg in route.segments] == [2500, 0, 2000]
    assert route.city_visits == 4


def test_reproducible_results():
    data = demo()
    results = [solve_snapshot(data) for _ in range(10)]
    assert all(r.proven_criteria == 3 for r in results)
    assert len({r.proposal_id for r in results}) == 10
    assert len({r.model_dump_json(exclude={"proposal_id"}) for r in results}) == 1
    assert len(results[0].existing_assigned_ids) == 7
    result = results[0]
    assert [u.position_id for u in result.unassigned] == ["sales-З-14-1"]
    assert (result.total_cost_kopecks, result.new_empty_m) == (1_640_000, 3_600)
    print(f"\n{result.snapshot_id} · {len(results)} совпадающих расчётов · условия заданы вручную")
    for route in result.routes:
        stops = " → ".join(visit.location_id for visit in route.visits)
        print(f"{route.trip_id}  {stops}  {route.duration_min} мин  "
              f"пик {route.peak_mass_kg} кг  {route.cost_kopecks / 100:.2f} руб.")
    print(f"С учётом прежних рейсов за день {result.total_cost_kopecks / 100:.2f} руб.")
    for item in result.unassigned:
        print(f"{item.position_id}  {item.reason_code}  {item.measured_kg} кг при лимите {item.limit_kg} кг")


def test_inputs_and_permissions(tmp_path):
    files = generate_sample_data(tmp_path)
    book = load_workbook(files["sales_orders.xlsx"], read_only=True)
    try:
        assert book["Orders"]["A18"].value == "З-15"
    finally:
        book.close()
    assert FLEET.existing_trips[0].status == "planned"
    assert SettlementsReadInput.model_validate(dict(carrier_id=CARRIER.carrier_id,
        period={"date_from": FLEET.planning_date, "date_to": FLEET.planning_date}))
    session = Session(*issue_context(run_id="check", scope="P1", snapshots={}))
    with pytest.raises(ToolError,match="ACCESS_DENIED"):
        session.authorize("settlements_read")
    schema = json.loads((Path(__file__).parents[1]/"mcp_servers/mcp-manifest.json").read_text(encoding="utf8"))
    assert {tool["name"] for tool in schema["tools"]} == {
        "planning_snapshot_get","routing_solve","geocode_address","settlements_read"}


def test_manifest_and_output_shapes():
    from mcp_servers.schemas import OUTPUT_MODELS
    root = Path(__file__).parents[1]
    packaged = root/"mcp_servers/mcp-manifest.json"
    source = root.parent/"mcp-servers/mcp-manifest.json"
    if source.is_file():  # Репозиторий, в образе хранится только рабочая копия.
        assert packaged.read_bytes() == source.read_bytes()
    m = json.loads(packaged.read_text(encoding="utf8"))
    assert m["manifestVersion"] == "1.1.0"
    for tool in m["tools"]:
        if tool["enabledInP1"]:
            layout = OUTPUT_MODELS[tool["name"]].model_json_schema(mode="serialization")
            schema = tool["outputSchema"]
            assert layout.pop("$defs", {}) == schema.get("$defs", {})
            assert layout == schema["properties"]["data"]


def test_equipment_window_and_earliest_return():
    r = solve_snapshot(demo())
    for route in r.routes:
        assert route.duration_min < 100  # Нет простоя вплоть до конца смены.
        assert route.visits[-1].departure_min + route.segments[-1].duration_min == route.end_min
    for field in ({"equipment":["liftgate"]}, {"volume_l":18001},
                  {"temperature":Temperature(min_c=-10,max_c=0)},
                  {"window":Window(start_min=400,end_min=450)},
                  {"dimensions":Dimensions(length_mm=3001,width_mm=800,height_mm=900)}):
        result = solve_snapshot(case([order(1,"A",500).model_copy(update=field)], [CARRIER]))
        assert not result.routes
        assert result.unassigned


def test_existing_plans_do_not_duplicate_positions():
    s = demo()
    result = solve_snapshot(s)
    current = {i for r in result.routes for stop in r.visits for i in stop.pickup_position_ids}
    assert len(current) == 6
    assert not current.intersection(result.existing_assigned_ids)
    assert all(c.prior == 8 and c.added == 4 for c in result.counters if c.resource_type != "carrier_trip")
    assert len({i.position_id for i in s.payload.orders}) == 14
