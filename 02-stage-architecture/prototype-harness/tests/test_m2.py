"""М2, AI-04 и решение человека. Все действия над временными данными."""
import json
from hashlib import sha256

import pytest

from data.generate_sample_data import generate_sample_data
from harness.audit import Run
from harness.draft import assignments, rebuild
from harness.pipeline import Decision
from harness.report import render, rub
from harness.session import MANAGER, Session, Refused
from harness.validation import validate
from mcp_servers.schemas import RoutingResult, Snapshot, Window, canonical_json
from mcp_servers.snapshot_server import make_snapshot
from test_solver import CARRIER, FLEET, OWN, case, demo, order, solve_snapshot


@pytest.fixture(scope="module")
def base():
    return solve_snapshot(demo())


def codes(snap, plan):
    return {i.code for i in validate(snap, plan).issues}


def change(snapshot, **values):
    return make_snapshot(snapshot.payload.model_copy(update=values))


@pytest.mark.parametrize("mass", [3000, 3001])
def test_mass_boundary(base, mass):
    s = demo()
    rows = [o.model_copy(update={"mass_kg":mass-1300}) if o.order_id=="З-10" else o for o in s.payload.orders]
    snap = change(s, orders=rows)
    plan = rebuild(snap, base, assignments(s, base))
    check = validate(snap, plan)
    assert check.valid == (mass == 3000)
    if mass > 3000:
        overload = next(i for i in check.issues if i.code == "MASS")
        assert overload.subject == "R-42 · WH-01 → B"
        assert (overload.actual, overload.expected, overload.unit) == ("3001", "3000", "кг")


@pytest.mark.parametrize("total", [14, 15])
@pytest.mark.parametrize("kind", ["vehicle", "driver", "carrier_trip"])
def test_day_limits(base, total, kind):
    if kind == "carrier_trip":
        resources = [CARRIER]
        previous = []
        fixed = []
        nodes = FLEET.matrix.node_ids[1:total]
        key = CARRIER.trip_id
    else:
        resources = [OWN.model_copy(update={"driver_id":"V-02"} if kind=="vehicle" else {"vehicle_id":"T-02"})]
        previous = FLEET.existing_trips
        fixed = demo().payload.orders[:7]
        nodes = list("ABCDEF"[:total-9])
        key = "T-01" if kind == "vehicle" else "V-01"
    free = [order(i, node, 100) for i,node in enumerate(nodes, 30)]
    snap = case(fixed + free, resources, previous)
    plan = rebuild(snap, base, {resources[0].resource_id:[o.position_id for o in free], "":[]})
    check = validate(snap, plan)
    assert check.valid == (total == 14)
    if not check.valid:
        assert [(v.code,v.subject,v.actual) for v in check.issues] == [("VISITS",f"{kind} · {key}","15")]


@pytest.mark.parametrize("field,value,code",[
    ("volume_l",18001,"VOLUME"), ("cargo_group","frozen","CARGO"),
    ("length_mm",3001,"LENGTH_MM"), ("width_mm",2001,"WIDTH_MM"), ("height_mm",2201,"HEIGHT_MM"),
    ("min_c",5,"TEMPERATURE"), ("equipment",["liftgate"],"EQUIPMENT"),
    ("window",Window(start_min=661,end_min=662),"WINDOW"),
])
def test_compatibility(base, field, value, code):
    item = order(8,"A",720)
    if field.endswith("_mm"):
        item = item.model_copy(update={"dimensions":item.dimensions.model_copy(update={field:value})})
    elif field=="min_c":
        item = item.model_copy(update={"temperature":item.temperature.model_copy(update={field:value})})
    else:
        item = item.model_copy(update={field:value})
    s = case([item],[CARRIER])
    result = rebuild(s,base,{CARRIER.resource_id:[item.position_id], "":[]})
    assert code in codes(s,result)


@pytest.mark.parametrize("field,code",[
    ("mass","LEG_LOAD_KG"), ("minutes","LEG_DURATION_MIN"), ("total","TOTAL_COST"),
    ("visit","CITY_FLAG"), ("stop","LOCATION"), ("service","SERVICE"),
    ("time","TRAVEL"), ("cover","COVERAGE"), ("prior","RESERVED"), ("limit","COUNTERS"),
    ("hash","SNAPSHOT"), ("price","COST_KOPECKS"), ("reason","REASON"), ("load","PRECEDENCE"),
])
def test_mutations(base,field,code):
    data = base.model_dump()
    t = data["routes"][0]
    v = t["visits"][1]
    if field == "mass":
        t["segments"][0]["load_kg"] -= 1
    elif field == "minutes":
        t["segments"][0]["duration_min"] += 1
    elif field == "total":
        data["total_cost_kopecks"] += 1
    elif field == "visit":
        v["city_visit"] = False
    elif field == "stop":
        v["location_id"] = "G"
    elif field == "service":
        v["departure_min"] -= 1
    elif field == "time":
        v["arrival_min"] -= 1
    elif field == "cover":
        data["unassigned"].clear()
    elif field == "prior":
        data["existing_assigned_ids"].pop()
    elif field == "limit":
        data["counters"][0]["added"] = 1
    elif field == "hash":
        data["snapshot_sha256"] = "0"*64
    elif field == "price":
        t["cost_kopecks"] += 1
    elif field == "reason":
        data["unassigned"][0]["measured_kg"] = 250
    else:
        t["visits"][0]["pickup_position_ids"].remove(v["delivery_position_ids"][0])
    assert code in codes(demo(),RoutingResult.model_validate(data))


def test_shift_and_overlap(base):
    s = demo()
    r = OWN.model_copy(update={"availability":Window(start_min=660,end_min=670)})
    snap = change(s, resources=[r,CARRIER])
    plan = rebuild(snap,base,assignments(s,base))
    assert "AVAILABILITY" in codes(snap,plan)
    data = base.model_dump()
    data["routes"][0]["start_min"] -= 1
    assert {"OVERLAP","AVAILABILITY"} <= codes(s,RoutingResult.model_validate(data))


def test_pickup_and_merged_stop():
    # Забор 2300 кг возможен только после обеих выгрузок.
    orders = [order(1,"A",800),order(2,"A",900),order(3,"B",2300,source="supply")]
    s = case(orders)
    result = solve_snapshot(s)
    check = validate(s,result)
    assert check.valid and check.trips["R-42"]["city_visits"] == 4
    assert [x["load_kg"] for x in check.trips["R-42"]["segments"]] == [1700,0,2300]


def test_return_to_same_address_counts_again(base):
    rows = [order(1,"A",800), order(3,"B",2000,source="supply"), order(2,"A",900)]
    snap = case(rows)
    result = rebuild(snap,base,{"T-01":[o.position_id for o in rows],"":[]})
    check = validate(snap,result)
    assert check.valid and check.trips["R-42"]["city_visits"] == 5
    assert [x["load_kg"] for x in check.trips["R-42"]["segments"]] == [1700,900,2900,2000]


def test_report_from_same_facts(base):
    s = demo()
    check = validate(s,base)
    assert check.valid
    imported = {"positions":list(range(15)), "issues":[], "comments":{"X":"NOT_FOR_REPORT"}}
    one = render(s,base,check,1,"pending",imported,[])
    two = render(Snapshot.model_validate_json(canonical_json(s)),
                 RoutingResult.model_validate_json(canonical_json(base)),validate(s,base),1,"pending",imported,[])
    assert one == two and b"NOT_FOR_REPORT" not in one
    text = one.decode("utf8")
    assert rub(123456789) == "1 234 567,89 руб."
    for t in [*s.payload.existing_trips,*base.routes]:
        assert t.trip_id in text and rub(t.cost_kopecks) in text and f"{t.end_min-t.start_min} мин" in text
        for v in t.visits:
            assert all(key in text for key in v.pickup_position_ids+v.delivery_position_ids)
    for value in ("16 400,00 руб.","[EQUIPMENT]","8 + 4 = 12 / 14","4200 кг при пределе 3000 кг",
                  "WH-01 → B   2100 кг","B → C   1500 кг","A → WH-01   0 кг","отдельный расчёт"):
        assert value in text


@pytest.fixture
def session(tmp_path):
    folder = tmp_path / "inputs"
    generate_sample_data(folder)
    s = Session(folder,Run(tmp_path),"scripted_input")
    def review(pos,order,offer):
        if pos.order_id=="З-08":
            return Decision("correct",order.model_copy(update={"equipment":["liftgate"],
                            "window":Window(start_min=660,end_min=720)}))
        return Decision("excel")
    s.calculate(manual=True,review=review)
    assert s.status == "pending"
    return s


def journal(s):
    return [json.loads(l) for l in (s.run.path/"audit_log.jsonl").read_text(encoding="utf8").splitlines()]


def test_role_cancel_approve_and_replay(session):
    s = session
    for role in ["driver","mechanic","head","maintenance","transport_manager","unknown"]:
        with pytest.raises(Refused,match="ROLE_DENIED"):
            s.decide("approve",s.ticket,role)
    s.decide("cancel",s.ticket,MANAGER)
    assert s.status=="pending" and not (s.run.path/"v01-decision.json").exists()
    before = s.report
    s.decide("approve",s.ticket,MANAGER)
    assert s.status=="approved"
    decision = json.loads((s.run.path/"v01-decision.json").read_bytes())
    assert decision["sent"]==0 and decision["reviewed_sha256"]==sha256(before).hexdigest()
    assert decision["report_sha256"]==sha256((s.run.path/"v01-approved.txt").read_bytes()).hexdigest()
    for action in ("approve","reject"):
        with pytest.raises(Refused,match="NOT_OPEN"):
            s.decide(action,s.ticket,MANAGER,"проверка повтора")
    assert sum(e["event"]=="plan_approval" for e in journal(s))==1
    assert [e["phase"] for e in journal(s) if e["event"]=="validation_result"]==["draft","decision"]


def test_revision_block_and_reject(session):
    s = session
    old = s.ticket
    groups = assignments(s.snapshot,s.plan)
    groups["T-01"].extend(groups["TK-03"])
    groups["TK-03"] = []
    s.revise(groups,old,MANAGER)
    assert s.status=="blocked" and s.version==2 and "15 / 14" in s.report.decode()
    for action,token,code in (("approve",old,"STALE_VERSION"),("approve",s.ticket,"M2_BLOCKED"),
                              ("reject",s.ticket,"REASON_REQUIRED")):
        with pytest.raises(Refused,match=code):
            s.decide(action,token,MANAGER)
    s.decide("reject",s.ticket,MANAGER,"Лимит визитов")
    assert s.status=="rejected" and (s.run.path/"v01-pending.txt").exists()
    assert json.loads((s.run.path/"v02-decision.json").read_bytes())["reason"]=="Лимит визитов"
    assert not any(e["event"]=="plan_approval" for e in journal(s))


def test_tampering_blocks_decision(session):
    s = session
    files = [s.directory/"fleet_and_matrix.json",s.directory/"sales_orders.xlsx",s.run.path/"v01-pending.txt",
             s.run.path/"v01-plan.json",s.run.path/"v01-m2.json",s.run.path/"planning_snapshot.json"]
    for path in files:
        original = path.read_bytes()
        if path.name == "fleet_and_matrix.json":
            raw = json.loads(original)
            raw["resources"][0]["availability"]["end_min"]=665
            path.write_text(json.dumps(raw),encoding="utf8")
        else:
            path.write_bytes(original+b" ")
        with pytest.raises(Refused,match="INPUT_CHANGED|ARTIFACT_CHANGED"):
            s.decide("approve",s.ticket,MANAGER)
        path.write_bytes(original)
    assert s.status=="pending" and not (s.run.path/"v01-decision.json").exists()
