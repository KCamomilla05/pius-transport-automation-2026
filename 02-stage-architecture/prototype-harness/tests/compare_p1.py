"""Опыт 2.5. Отдельные выгрузки для технического контроля и работы участника."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import statistics
import sys
import time
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness.audit import Run
from harness.pipeline import Decision
from harness.session import Session, INPUTS
from harness.validation import validate
from harness.report import render
from mcp_servers.schemas import RoutingResult, Snapshot, Window, canonical_json

ROOT = Path(__file__).resolve().parents[1]
EXP = ROOT.parent / "experiments"
INPUT = EXP / "2.5-inputs"
MODES = "ABBAAB"  # B в JSON соответствует варианту В.
REFERENCE = {
    "U11": [("window", 600, 720, False), ("equipment", "liftgate")],
    "U13": [("window", 960, None, True)],
    "U14": [("temperature", 2, 6)],
}


def read(path):
    return json.loads(path.read_bytes())


def digest(data):
    return hashlib.sha256(data).hexdigest()


def control(pos, order, offer):
    if pos.order_id != "З-08":
        return Decision("excel")
    values = {"equipment": ["liftgate"], "window": Window(start_min=660, end_min=720)}
    corrected = order.model_copy(update=values)
    if offer.candidate == corrected:
        return Decision("confirm")
    return Decision("correct", corrected)


def run_series():
    folder = ROOT / "runs" / ("technical-" + uuid4().hex)
    print("Технический контроль", folder, flush=True)
    for step, mode in enumerate(MODES, 1):
        run = Run(folder)
        session = Session(INPUT, run, actor="scripted_input")
        start = time.perf_counter_ns()
        session.calculate(manual=mode == "A", review=control)
        elapsed = round((time.perf_counter_ns()-start)/1_000_000)
        run.save("timing.json", dict(run_id=run.id, pair=(step+1)//2, step=step, mode=mode,
                 actor=session.actor, active_ms=None, wall_ms=elapsed, status=session.status))
    return folder


def score(extraction):
    expected = Counter((cell, *fact) for cell, items in REFERENCE.items() for fact in items)
    observed = Counter((item["ref"].split("/")[-1], *fact)
                       for item in extraction.values() for fact in item["facts"])
    return dict(tp=sum((expected & observed).values()), fp=sum((observed-expected).values()),
                fn=sum((expected-observed).values()))


def capture(root, inputs):
    time_info = read(root / "timing.json")
    assert time_info["run_id"] == root.name
    assert time_info["mode"] == MODES[time_info["step"]-1]
    assert read(root / "sources.json")["inputs"] == inputs
    events = [json.loads(l) for l in (root/"audit_log.jsonl").read_text(encoding="utf8").splitlines()]
    assert all(e["run_id"] == root.name for e in events)
    calls = [e for e in events if e["event"] == "mcp_call_finished"]
    assert Counter(e["call_id"] for e in calls) == Counter(
        e["call_id"] for e in events if e["event"] == "mcp_call_started")
    assert all(e["status"] == "ok" for e in calls)
    assert Counter(e["tool"] for e in calls) == {"geocode_address":15,"planning_snapshot_get":1,"routing_solve":1}
    snap = Snapshot.model_validate_json((root / "planning_snapshot.json").read_bytes())
    plan = RoutingResult.model_validate_json((root / "v01-plan.json").read_bytes())
    validation = validate(snap,plan)
    assert validation.data() == read(root/"v01-m2.json")
    status = time_info["status"]
    assert status in ("pending","blocked")
    buf = render(snap,plan,validation,1,status,read(root/"import.json"),read(root/"exclusions.json"))
    assert buf == (root/f"v01-{status}.txt").read_bytes()
    answers = read(root/"extraction.json")
    requests = [item for item in answers.values() if "raw_answer" in item]
    decisions = read(root/"decisions.json")
    assert len(decisions) == 5 and all(v["actor"] == time_info["actor"] for v in decisions.values())
    if time_info["actor"]=="participant":
        assert sum(time_info["review_ms"].values()) == time_info["active_ms"]
    deviations = []
    for key, row in decisions.items():
        expected = row["original"]
        if key == "sales-З-08-1":
            expected = {**expected,"window":{"start_min":660,"end_min":720},"equipment":["liftgate"]}
        if row["confirmed"] != expected:
            deviations.append(key)
    remaining = {u.position_id for u in plan.unassigned}
    applied = [o for o in snap.payload.orders if o.position_id not in remaining]
    controls = {k:v for k,v in plan.model_dump().items() if k not in ("proposal_id","snapshot_id","snapshot_sha256")}
    return dict(**time_info, inputs_match=True, actions={k:v["action"] for k,v in decisions.items()},
                confirmed={k:v["confirmed"] for k,v in decisions.items()},
                changed_rows=sum(v["confirmed"] is not None and v["confirmed"]!=v["original"] for v in decisions.values()),
                deviations=deviations, llm_calls=len(requests),
                llm_ms=sum(x["duration_ms"] for x in requests),
                prompt_tokens=sum(x["prompt_eval_count"] for x in requests),
                answer_tokens=sum(x["eval_count"] for x in requests),
                llm_results={x["ref"].split("/")[-1]:{"codes":x["codes"],"facts":x["facts"],
                             "duration_ms":x["duration_ms"],"load_duration_ns":x.get("load_duration"),
                             "response":json.loads(x["raw_answer"])} for x in requests},
                extraction=score(answers) if len(requests)==5 else None,
                mcp_pairs=len(calls),solver_ms=next(e["duration_ms"] for e in calls if e["tool"]=="routing_solve"),
                accepted=len(snap.payload.orders),assigned=len(applied),assigned_kg=sum(o.mass_kg for o in applied),
                cost_kopecks=plan.total_cost_kopecks, issues=len(validation.issues),
                semantic_input=digest(canonical_json(snap.payload.model_dump(exclude={"snapshot_id"}))),
                route_facts=digest(canonical_json(controls)),report_sha256=digest(buf),events=len(events))


def summarize(folder):
    inputs = {nm:digest((INPUT/nm).read_bytes()) for nm in INPUTS}
    rows = sorted([capture(f.parent,inputs) for f in folder.glob("run-*/timing.json")],key=lambda r:r["step"])
    assert rows and len({r["actor"] for r in rows})==1
    assert len(set(r["step"] for r in rows))==len(rows)
    pairs=[]
    for number in range(1,4):
        pair = {r["mode"]:r for r in rows if r["pair"]==number}
        if set(pair) != {"A","B"}:
            continue
        a,b = pair["A"],pair["B"]
        same_inputs = a["semantic_input"] == b["semantic_input"]
        same_routes = a["route_facts"] == b["route_facts"]
        matches_control = not a["deviations"] and not b["deviations"]
        comparable = (matches_control and a["llm_calls"]==0 and b["llm_calls"]==5
                      and same_inputs and same_routes
                      and not a["issues"] and not b["issues"])
        active = b["active_ms"]-a["active_ms"] if a["active_ms"] is not None else None
        pairs.append(dict(pair=number,same_inputs=same_inputs,same_routes=same_routes,
                          matches_control=matches_control,comparable=comparable,active_delta_ms=active,
                          wall_delta_ms=b["wall_ms"]-a["wall_ms"]))
    def median(key):
        numbers = [r[key] for r in pairs if r["comparable"] and r[key] is not None]
        return statistics.median(numbers) if numbers else None
    return dict(actor=rows[0]["actor"],inputs=inputs,runs=rows,pairs=pairs,
                comparable_pairs=sum(p["comparable"] for p in pairs),
                active_delta_median_ms=median("active_delta_ms"),wall_delta_median_ms=median("wall_delta_ms"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--technical",action="store_true",help="технические повторы с реальной Qwen")
    source.add_argument("--trial",type=Path,help="каталог собранных прогонов")
    opts = parser.parse_args()
    folder = run_series() if opts.technical else opts.trial
    result = summarize(folder)
    (folder/"summary.json").write_text(json.dumps(result,ensure_ascii=False,indent=2)+"\n",encoding="utf8")
    print("Сохранено",folder/"summary.json")
