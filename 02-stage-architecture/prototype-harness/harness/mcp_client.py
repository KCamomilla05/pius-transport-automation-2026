"""Синхронный stdio-клиент только для двух фаз P1, один вызов за раз."""
from __future__ import annotations

import json
import subprocess
from threading import Timer
from time import monotonic
from uuid import uuid4

from pydantic import ValidationError

from mcp_servers.local_transport import launch_stdio
from mcp_servers.schemas import (
    GeocodeEntry, GeocodeInput, GeocodeResult, INPUT_MODELS, OUTPUT_MODELS, RoutingResult,
    Snapshot, canonical_json,
)
from mcp_servers.security import ToolError
from mcp_servers.stdio_server import MANIFEST_PATH, MAX_MESSAGE_BYTES, PROTOCOL_VERSION, decode_json
from .audit import Run

MANIFEST = json.loads(MANIFEST_PATH.read_text(encoding="utf8"))
TOOLS = {t["name"]: t for t in MANIFEST["tools"] if t["enabledInP1"]}
ADDRESS = "geocode_address"
READ = "planning_snapshot_get"
SOLVE = "routing_solve"


def check_result(packet: dict, tool: str, run_id: str, rpc_id: int):
    """Не доверять ни тексту инструмента, ни связи ответа с текущим сеансом."""
    env = packet.get("structuredContent")
    if (not isinstance(env, dict) or env.get("tool") != tool or env.get("run_id") != run_id
            or type(env.get("rpc_id")) is not int or env["rpc_id"] != rpc_id):
        raise ToolError("RESPONSE_MISMATCH")
    if packet.get("isError") is True:
        code = env.get("error_code")
        allowed = {"ACCESS_DENIED", "INPUT_SCHEMA", "SOLVER_BUSY", "SOLVER_FAILED",
                   "CALL_LIMIT", "INVALID_OUTPUT", "INTERNAL_ERROR", "INVALID_MODEL"}
        raise ToolError(code if isinstance(code, str) and code in allowed else "TOOL_ERROR")
    if packet.get("isError") is not False or set(env) != {"rpc_id", "tool", "run_id", "data"}:
        raise ToolError("INVALID_ENVELOPE")
    try:
        return OUTPUT_MODELS[tool].model_validate(env["data"])
    except ValidationError as exc:
        raise ToolError("OUTPUT_SCHEMA") from exc


class Channel:
    def __init__(self, run: Run, *, catalog: list[GeocodeEntry] | None = None,
                 snapshot: Snapshot | None = None):
        if (catalog is None) == (snapshot is None):
            raise ValueError("Один сеанс обслуживает одну фазу")
        self.run = run
        self.catalog = catalog or []
        self.snapshot = snapshot
        self.allowed = [ADDRESS] if catalog is not None else [READ, SOLVE]
        self.next_tool = self.allowed[0]
        self.rpc_id = 0
        self.channel_id = uuid4().hex
        self.process = None

    def __enter__(self):
        if MANIFEST["protocolVersion"] != PROTOCOL_VERSION or set(TOOLS) != {ADDRESS, READ, SOLVE}:
            raise ToolError("INVALID_MANIFEST")
        try:
            try:
                self.process = launch_stdio(run_id=self.run.id, scope="P1", geocodes=self.catalog,
                                            snapshots=[self.snapshot] if self.snapshot else [],
                                            operations=self.allowed)
            except OSError as exc:
                raise ToolError("MCP_UNAVAILABLE") from exc
            start = self._rpc("initialize", {"protocolVersion": PROTOCOL_VERSION,
                                             "capabilities": {},
                                             "clientInfo": {"name": "transport-p1", "version": "2.3"}})
            if (start.get("protocolVersion") != PROTOCOL_VERSION
                    or not isinstance(start.get("capabilities"), dict)
                    or "tools" not in start["capabilities"]):
                raise ToolError("PROTOCOL_MISMATCH")
            self._rpc("notifications/initialized", {}, notify=True)
            names = self._rpc("tools/list", {}).get("tools")
            expected = [{key: TOOLS[name][key] for key in
                         ("name", "description", "inputSchema", "outputSchema")} for name in self.allowed]
            if not isinstance(names, list) or len(names) != len(expected) or any(t not in names for t in expected):
                raise ToolError("TOOL_LIST_MISMATCH")
            self.run.event("mcp_connected", channel_id=self.channel_id, tools=self.allowed,
                           protocol=PROTOCOL_VERSION)
            return self
        except BaseException as exc:
            self.close()
            self.run.event("mcp_connection_failed", channel_id=self.channel_id, tools=self.allowed,
                           error_code=exc.code if isinstance(exc, ToolError) else "MCP_INTERRUPTED")
            raise

    def close(self):
        proc = self.process
        if proc is not None:
            try:
                proc.communicate(timeout=1)
            except (subprocess.TimeoutExpired, OSError):
                proc.kill()
                proc.wait()
            finally:
                proc.stdin.close()
                proc.stdout.close()
                self.process = None

    def __exit__(self, *_):
        self.close()

    def _rpc(self, method: str, params: dict, timeout_ms: int = 15000, *, notify=False) -> dict:
        proc = self.process
        if proc is None or proc.poll() is not None:
            raise ToolError("MCP_DISCONNECTED")
        msg = dict(jsonrpc="2.0", method=method, params=params)
        if not notify:
            self.rpc_id += 1
            msg["id"] = self.rpc_id
        raw = canonical_json(msg) + b"\n"
        if len(raw) > MAX_MESSAGE_BYTES:
            raise ToolError("INPUT_LIMIT")
        # На Windows select не поддерживает анонимные каналы. Завершение дочернего
        # процесса разблокирует чтение и исключает использование запоздалого ответа.
        deadline = monotonic() + timeout_ms / 1000
        timer = Timer(timeout_ms / 1000, proc.kill)
        timer.start()
        try:
            proc.stdin.write(raw)
            proc.stdin.flush()
            if notify:
                return {}
            line = proc.stdout.readline(MAX_MESSAGE_BYTES + 1)
        except OSError as exc:
            raise ToolError("MCP_TIMEOUT" if monotonic() >= deadline else "MCP_DISCONNECTED") from exc
        finally:
            timer.cancel()
        if monotonic() >= deadline:
            raise ToolError("MCP_TIMEOUT")
        if not line:
            raise ToolError("MCP_DISCONNECTED")
        if not line.endswith(b"\n") or len(line) > MAX_MESSAGE_BYTES:
            raise ToolError("INVALID_FRAME")
        try:
            response = decode_json(line)
        except (ValueError, RecursionError) as exc:
            raise ToolError("INVALID_FRAME") from exc
        if (not isinstance(response, dict) or response.get("jsonrpc") != "2.0"
                or type(response.get("id")) is not int or response["id"] != self.rpc_id
                or "error" in response or not isinstance(response.get("result"), dict)):
            raise ToolError("RPC_ERROR")
        return response["result"]

    def call(self, name: str, arguments: dict):
        op = name if name in TOOLS else "unknown"
        limit = TOOLS[op]["timeoutMs"] if op in TOOLS else 0
        context = dict(call_id=uuid4().hex, channel_id=self.channel_id, tool=op,
                       rpc_id=self.rpc_id + 1, timeout_ms=limit)
        if self.snapshot:
            context.update(snapshot_id=self.snapshot.payload.snapshot_id,
                           snapshot_version=self.snapshot.payload.snapshot_version,
                           snapshot_sha256=self.snapshot.sha256)
        self.run.event("mcp_call_started", **context)
        begin = monotonic()
        status = "error"
        code = "MCP_INTERRUPTED"
        try:
            if name not in self.allowed or name != self.next_tool:
                raise ToolError("ACCESS_DENIED")
            try:
                INPUT_MODELS[name].model_validate(arguments)
            except ValidationError as exc:
                raise ToolError("INPUT_SCHEMA") from exc
            if self.snapshot:
                s = self.snapshot.payload
                required = (dict(planning_date=s.planning_date, scope=s.scope,
                                 snapshot_version=s.snapshot_version) if name == READ else
                            dict(snapshot_id=s.snapshot_id, mode="initial"))
                if arguments != required:
                    raise ToolError("ACCESS_DENIED")
            packet = self._rpc("tools/call", {"name": name, "arguments": arguments}, limit)
            result = check_result(packet, name, self.run.id, self.rpc_id)
            if name == READ:
                if result != self.snapshot:
                    raise ToolError("SNAPSHOT_MISMATCH")
                self.next_tool = SOLVE
            elif name == SOLVE:
                if (result.snapshot_sha256 != self.snapshot.sha256 or result.snapshot_id != s.snapshot_id
                        or result.snapshot_version != s.snapshot_version):
                    raise ToolError("SNAPSHOT_MISMATCH")
                self.next_tool = None
                if result.status != "ok":
                    raise ToolError("SOLVER_" + result.status.upper())
                context["result_ref"] = result.proposal_id
            status, code = "ok", None
            return result
        except ToolError as exc:
            code = exc.code
            if code == "ACCESS_DENIED":
                self.run.event("operation_denied", **context, error_code=code)
            raise
        finally:
            self.run.event("mcp_call_finished", **context, status=status, error_code=code,
                           duration_ms=round(1000 * (monotonic() - begin)))

    def locate(self, address: GeocodeInput) -> GeocodeResult:
        return self.call(ADDRESS, address.model_dump())

    def solve(self) -> RoutingResult:
        s = self.snapshot.payload
        checked = self.call(READ, dict(planning_date=s.planning_date, scope=s.scope,
                                       snapshot_version=s.snapshot_version))
        return self.call(SOLVE, dict(snapshot_id=checked.payload.snapshot_id, mode="initial"))
