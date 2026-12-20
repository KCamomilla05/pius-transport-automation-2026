"""Однопользовательский сеанс P1. Решение относится к одной предъявленной версии."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from hashlib import file_digest, sha256
from pathlib import Path
from threading import RLock

from mcp_servers.schemas import RoutingResult, Snapshot, canonical_json
from mcp_servers.security import ToolError
from .audit import Run
from .draft import rebuild
from .pipeline import Reviewer, execute
from .report import TEMPLATE, render
from .validation import Check, validate

MANAGER = "planning_manager"
INPUTS = ("supply_orders.xlsx", "sales_orders.xlsx", "fleet_and_matrix.json")
SOURCES = ("planning_snapshot.json", "proposal.json", "import.json", "exclusions.json",
           "extraction.json", "decisions.json")


class Refused(Exception):
    """Код зарегистрированного отказа."""


def _digest(content: bytes) -> str:
    return sha256(content).hexdigest()


def _files(folder: Path, names) -> dict[str, str]:
    result = {}
    for name in names:
        with (folder / name).open("rb") as stream:
            result[name] = file_digest(stream, "sha256").hexdigest()
    return result


class Session:
    def __init__(self, directory: Path, run: Run, actor: str = "planning_manager_demo"):
        self.directory = directory
        self.run = run
        self.actor = actor
        self.version = 0
        self.status = "new"
        self.lock = RLock()
        self.snapshot: Snapshot
        self.plan: RoutingResult
        self.check: Check
        self.report: bytes

    def calculate(self, *, manual: bool = False, review: Reviewer | None = None, reserve: bool = False) -> None:
        with self.lock:
            if self.status != "new":
                raise Refused("SESSION_USED")
            self.status = "running"
            self.run.actor = self.actor
            try:
                self._calculate(manual, review, reserve)
            except (Exception, KeyboardInterrupt) as exc:
                self.status = "failed"
                code = exc.code if isinstance(exc, ToolError) else type(exc).__name__
                self.run.event("run_failed", error_code=code)
                raise

    def _calculate(self, manual: bool, review: Reviewer | None, reserve: bool) -> None:
        try:
            for name in INPUTS:
                if (self.directory / name).stat().st_size > 2 * 1024 * 1024:
                    raise ValueError(f"Превышен лимит входного файла {name}")
            self.inputs = _files(self.directory, INPUTS)
        except (ValueError, OSError) as exc:
            self.run.event("import_result", error_code=type(exc).__name__)
            raise
        plan = execute(self.directory, self.run, manual=manual, review=review, actor=self.actor,
                       reserve=reserve)
        root = self.run.path
        self.sources = _files(root, SOURCES)
        self.snapshot = Snapshot.model_validate_json((root / "planning_snapshot.json").read_bytes())
        raw = json.loads((root / "import.json").read_bytes())
        self.imported = {k: raw[k] for k in ("positions", "issues")}
        self.omitted = json.loads((root / "exclusions.json").read_bytes())
        if self.inputs != _files(self.directory, INPUTS):
            self._deny("INPUT_CHANGED")
        self.run.save("sources.json", {"inputs": self.inputs, "artifacts": self.sources})
        self._publish(plan)

    def _context(self) -> dict:
        return dict(snapshot_id=self.snapshot.payload.snapshot_id,
                    snapshot_version=self.snapshot.payload.snapshot_version,
                    snapshot_sha256=self.snapshot.sha256, draft_version=self.version,
                    proposal_id=self.plan.proposal_id, actor=self.actor)

    def _deny(self, code: str, role: str = MANAGER):
        context = self._context() if self.version else {"actor": self.actor}
        self.run.event("operation_denied", **context, role=role, error_code=code)
        raise Refused(code)

    def _validate(self, phase: str) -> Check:
        check = validate(self.snapshot, self.plan)
        self.run.event("validation_result", **self._context(), phase=phase, valid=check.valid,
                       codes=[i.code for i in check.issues], result_ref=self.prefix + "-m2.json")
        return check

    def _render(self, status: str, check: Check) -> bytes:
        return render(self.snapshot, self.plan, check, self.version, status, self.imported, self.omitted)

    def _write_report(self, status: str, content: bytes):
        name = f"{self.prefix}-{status}.txt"
        with (self.run.path / name).open("xb") as output:
            output.write(content)
        self.run.event("report_generated", **self._context(), template=TEMPLATE, status=status,
                       report_sha256=_digest(content), result_ref=name)

    def _publish(self, plan: RoutingResult):
        self.status = "preparing"
        self.version += 1
        self.prefix = f"v{self.version:02d}"
        self.plan = plan
        self.check = self._validate("draft")
        status = "pending" if self.check.valid else "blocked"
        self.run.save(self.prefix + "-plan.json", plan)
        self.run.save(self.prefix + "-m2.json", self.check.data())
        self.report = self._render(status, self.check)
        self._write_report(status, self.report)
        self.bound = {self.prefix + "-plan.json": _digest(canonical_json(plan)),
                      self.prefix + "-m2.json": _digest(canonical_json(self.check.data())),
                      f"{self.prefix}-{status}.txt": _digest(self.report)}
        self.ticket = _digest(canonical_json({**self._context(), "artifacts": self.bound}))
        self.status = status

    def _verify(self, ticket: str, role: str):
        if role != MANAGER:
            self._deny("ROLE_DENIED", role)
        if self.status not in ("pending", "blocked"):
            self._deny("NOT_OPEN")
        if ticket != self.ticket:
            self._deny("STALE_VERSION")
        try:
            if _files(self.directory, INPUTS) != self.inputs:
                self._deny("INPUT_CHANGED")
            if (_files(self.run.path, SOURCES) != self.sources or
                    _files(self.run.path, self.bound) != self.bound or
                    _digest(canonical_json(self.plan)) != self.bound[self.prefix + "-plan.json"] or
                    _digest(canonical_json(self.snapshot)) != self.sources["planning_snapshot.json"] or
                    _digest(self.report) != self.bound[f"{self.prefix}-{self.status}.txt"]):
                self._deny("ARTIFACT_CHANGED")
        except OSError:
            self._deny("FILE_UNAVAILABLE")

    def revise(self, groups: dict[str, list[str]], ticket: str, role: str):
        with self.lock:
            self._verify(ticket, role)
            plan = rebuild(self.snapshot, self.plan, groups)
            self.run.event("draft_changed", **self._context(), next_version=self.version + 1,
                           result_ref=f"v{self.version+1:02d}-plan.json")
            self._publish(plan)

    def decide(self, action: str, ticket: str, role: str, reason: str = ""):
        with self.lock:
            self._verify(ticket, role)
            if action == "cancel":
                self.run.event("decision_cancelled", **self._context())
                return
            if action not in ("approve", "reject"):
                self._deny("INVALID_ACTION")
            if action == "reject" and not 1 <= len(reason.strip()) <= 500:
                self._deny("REASON_REQUIRED")
            check = self._validate("decision")
            if action == "approve" and (not check.valid or self.status != "pending"):
                self._deny("M2_BLOCKED")
            if check != self.check or self._render(self.status, check) != self.report:
                self._deny("REPORT_MISMATCH")
            final = "approved" if action == "approve" else "rejected"
            content = self._render(final, check)
            record = dict(**self._context(), role=role, status=final, template=TEMPLATE,
                          decided_at=datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                          reason=reason.strip() if action == "reject" else None,
                          reviewed_sha256=_digest(self.report), report_sha256=_digest(content),
                          plan_sha256=self.bound[self.prefix + "-plan.json"], ticket=ticket,
                          sent=0)
            self._verify(ticket, role)
            # Файл решения создаётся однократно. Удалённой отправки в P1 нет.
            name = self.prefix + "-decision.json"
            self.run.save(name, record)
            self.status = final
            self.report = content
            self.run.event("plan_approval" if action == "approve" else "plan_rejection",
                           **self._context(), role=role, human_gate_status=final,
                           result_ref=name, report_sha256=_digest(content), sent=0)
            self._write_report(final, content)
