"""AI-06 и NFR-08. Управляемые отказы только в тестах, проверка полного порядка событий."""
import json
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import pytest

from harness import extraction, mcp_client
from harness.audit import Run
from harness.draft import assignments
from harness.import_excel import ImportFailure
from harness.pipeline import Decision
from harness.session import Session, Refused, MANAGER
from mcp_servers.schemas import Window
from mcp_servers.security import ToolError

INPUT = Path(__file__).resolve().parents[2] / "experiments" / "2.5-inputs"
CASES = ("llm_timeout", "solver_timeout", "offline", "local", "wrong_reply", "invalid_import")
CALL = ["mcp_call_started", "mcp_call_finished"]
VALIDATED = ["validation_result", "report_generated"]


def expected(case):
    events = ["run_started", "import_result"]
    if case == "invalid_import":
        return events + ["run_failed"]
    if case in ("offline", "local"):
        if case == "offline":
            events += ["mcp_connection_failed"]
        events += ["fallback_entered", "local_addresses"]
    else:
        events += ["mcp_connected"] + CALL * 15
    events += ["address_review"] + ["extraction_result"] * 7
    if case == "llm_timeout":
        events += ["extraction_started", "fallback_entered"]
    events += ["extraction_result"] * 7 + ["condition_review"] * 5 + ["snapshot_created"]
    if case == "wrong_reply":
        return events + ["mcp_connected"] + CALL + ["run_failed"]
    if case in ("llm_timeout", "solver_timeout"):
        events += ["mcp_connected"] + CALL * 2
    if case == "solver_timeout":
        events += ["fallback_entered"]
    if case != "llm_timeout":
        events += ["local_insertion"]
    events += ["proposal_received"] + VALIDATED
    if case == "local":
        return events + ["draft_changed"] + VALIDATED + ["validation_result", "operation_denied",
                "validation_result", "plan_rejection", "report_generated"]
    return events + ["operation_denied", "decision_cancelled", "validation_result",
                     "plan_approval", "report_generated", "operation_denied"]


def review(pos, order, offer):
    if pos.order_id == "З-08":
        return Decision("correct", order.model_copy(update={"equipment": ["liftgate"],
                        "window": Window(start_min=660, end_min=720)}))
    return Decision("excel")


def exercise(case: str, root: Path) -> dict:
    run = Run(root)
    folder = INPUT
    if case == "invalid_import":
        folder = run.path / "damaged"
        folder.mkdir()
        (folder / "fleet_and_matrix.json").write_bytes((INPUT / "fleet_and_matrix.json").read_bytes())
        (folder / "sales_orders.xlsx").write_bytes((INPUT / "sales_orders.xlsx").read_bytes())
        (folder / "supply_orders.xlsx").write_bytes(b"not an xlsx file")
    session = Session(folder, run, actor="scripted_input")
    rpc = mcp_client.Channel._rpc

    def controlled_rpc(self, method, params, *args, **kwargs):
        if method == "tools/call" and params["name"] == "routing_solve" and case == "solver_timeout":
            raise ToolError("MCP_TIMEOUT")
        result = rpc(self, method, params, *args, **kwargs)
        if method == "tools/call" and params["name"] == "planning_snapshot_get" and case == "wrong_reply":
            result["structuredContent"]["run_id"] = "run-other"
        return result

    with ExitStack() as stack:
        stack.enter_context(patch.object(mcp_client.Channel, "_rpc", controlled_rpc))
        if case == "offline":
            stack.enter_context(patch.object(mcp_client, "launch_stdio", side_effect=FileNotFoundError()))
        if case == "local":
            stack.enter_context(patch.object(mcp_client, "launch_stdio", side_effect=AssertionError("MCP")))
        fault = extraction.ModelError("OLLAMA_TIMEOUT") if case == "llm_timeout" else AssertionError("LLM")
        stack.enter_context(patch.object(extraction, "ask", side_effect=fault))
        if case in ("wrong_reply", "invalid_import"):
            with pytest.raises(ToolError if case == "wrong_reply" else ImportFailure):
                session.calculate(manual=True, review=review)
            assert session.status == "failed" and not (run.path / "proposal.json").exists()
        else:
            session.calculate(manual=case == "solver_timeout", reserve=case == "local", review=review)
            assert session.status == "pending" and session.check.valid
            assert len(session.plan.unassigned) == 1 and len(session.omitted) == 1
            if case == "local":
                assert session.plan.total_cost_kopecks == 1696000
                assert [v.location_id for v in session.plan.routes[0].visits] == ["WH-01","A","B","C","E","D"]
                groups = assignments(session.snapshot, session.plan)
                groups["T-01"].extend(groups["TK-03"])
                groups["TK-03"] = []
                session.revise(groups, session.ticket, MANAGER)
                assert session.status == "blocked" and any(i.code == "VISITS" for i in session.check.issues)
                with pytest.raises(Refused, match="M2_BLOCKED"):
                    session.decide("approve", session.ticket, MANAGER)
                session.decide("reject", session.ticket, MANAGER, "Тест лимита визитов")
            else:
                with pytest.raises(Refused, match="ROLE_DENIED"):
                    session.decide("approve", session.ticket, "driver")
                session.decide("cancel", session.ticket, MANAGER)
                session.decide("approve", session.ticket, MANAGER)
                with pytest.raises(Refused, match="NOT_OPEN"):
                    session.decide("approve", session.ticket, MANAGER)

    rows = [json.loads(line) for line in (run.path / "audit_log.jsonl").read_text(encoding="utf8").splitlines()]
    assert [r["event"] for r in rows] == expected(case)
    pairs = {}
    for i, row in enumerate(rows, 1):
        assert row["event_id"] == f"EV-{i:04d}" and row["run_id"] == run.id
        assert all(row[field] for field in ("ts", "actor", "object_id", "status"))
        if row["event"] == "mcp_call_started":
            assert row["call_id"] not in pairs
            pairs[row["call_id"]] = row
        if row["event"] == "mcp_call_finished":
            start = pairs.pop(row["call_id"])
            assert all(start.get(k) == row.get(k) for k in ("tool","rpc_id","channel_id","snapshot_sha256"))
        if row["event"] in ("plan_approval", "plan_rejection"):
            assert row["sent"] == 0 and row["actor"] == "scripted_input"
    assert not pairs
    assert not any(w in str(rows) for w in ("approve_plan", "гидроборт", "key_hex", "raw_answer"))
    if session.status == "failed":
        assert rows[-1]["error_code"] == ("RESPONSE_MISMATCH" if case == "wrong_reply" else "ImportFailure")
    return dict(case=case, run_id=run.id, expected=len(expected(case)), actual=len(rows),
                counts=Counter(r["event"] for r in rows), status=session.status,
                errors=[r["error_code"] for r in rows if r.get("error_code")], fallback=run.fallbacks,
                first_plan=json.loads((run.path / "v01-plan.json").read_bytes())["total_cost_kopecks"]
                if session.version else None,
                local=[(e["trials"], e["limited"]) for e in rows if e["event"] == "local_insertion"])


@pytest.mark.parametrize("case", CASES)
def test_failure_path(case, tmp_path):
    exercise(case, tmp_path)


def test_stopped_insertion_keeps_last_complete_plan(tmp_path, monkeypatch):
    """Малая квота обрывает сравнение вставок до выбора первой новой позиции."""
    from harness import draft

    monkeypatch.setattr(draft, "MAX_TRIALS", 1)
    run = Run(tmp_path)
    session = Session(INPUT, run, actor="scripted_input")
    session.calculate(reserve=True, review=review)
    rows = [json.loads(line) for line in (run.path / "audit_log.jsonl").read_text(encoding="utf8").splitlines()]
    insertion, = [e for e in rows if e["event"] == "local_insertion"]
    assert insertion["limited"] and insertion["trials"] == 1
    assert session.check.valid and not session.plan.routes
    assert len(session.plan.existing_assigned_ids) == 7
    assert len(session.plan.unassigned) == 7
