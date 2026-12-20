"""Minimal MCP 2025-11-25 stdio server with a trusted launch descriptor.

All input/output on stdin/stdout is newline-delimited UTF-8 JSON-RPC 2.0.
The trusted bootstrap is NOT a JSON-RPC request and never reaches the model.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Annotated

from pydantic import Field, StringConstraints, ValidationError

from .geocode_server import GeocodeCatalog, geocode_address
from .schemas import GeocodeEntry, INPUT_MODELS, OUTPUT_MODELS, Snapshot, StrictModel, canonical_json
from .security import Session, ToolError
from .snapshot_server import SnapshotStore, planning_snapshot_get
from .vrp_server import routing_solve

PROTOCOL_VERSION = "2025-11-25"
MANIFEST_PATH = Path(__file__).resolve().with_name("mcp-manifest.json")
MAX_MESSAGE_BYTES = 2 * 1024 * 1024
MAX_BOOTSTRAP_BYTES = 4 * 1024 * 1024


class Bootstrap(StrictModel):
    key_hex: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
    token: Annotated[str, StringConstraints(min_length=1, max_length=8192)]
    snapshots: Annotated[list[Snapshot], Field(max_length=4)]
    geocodes: Annotated[list[GeocodeEntry], Field(max_length=128)]


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _reject_constant(_):
    raise ValueError("nonfinite")


def decode_json(data: bytes):
    return json.loads(data.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_reject_constant)


def response(rpc_id, result) -> dict:
    return {"jsonrpc": "2.0", "id": rpc_id, "result": result}


def error(rpc_id, number: int, code: str) -> dict:
    return {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": number, "message": code}}


class MCPServer:
    def __init__(self, bootstrap: Bootstrap):
        self.session = Session(bytes.fromhex(bootstrap.key_hex), bootstrap.token)
        claims = self.session.claims()
        actual = {s.payload.snapshot_id: s.sha256 for s in bootstrap.snapshots}
        if (actual != claims.snapshots or any(s.payload.scope != claims.scope for s in bootstrap.snapshots)):
            raise ToolError("ACCESS_DENIED")
        self.store = SnapshotStore(bootstrap.snapshots)
        self.catalog = GeocodeCatalog(bootstrap.geocodes)
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        self.descriptions = {t["name"]: t for t in manifest["tools"]}
        if (manifest["protocolVersion"] != PROTOCOL_VERSION or set(self.descriptions) != set(INPUT_MODELS)
                or {name for name, tool in self.descriptions.items() if tool["enabledInP1"]} != set(OUTPUT_MODELS)):
            raise ToolError("INVALID_MANIFEST")
        self.initialized = False
        self.negotiated = False
        self.seen_ids = set()
        self.call_count = 0

    def _tool_response(self, rpc_id, code: str | None, tool: str, data=None):
        claims = self.session.claims()
        # The transport binds every result to the original request/channel.
        envelope = {"run_id": claims.run_id, "rpc_id": rpc_id, "tool": tool}
        if code is None:
            envelope["data"] = data
        else:
            envelope["error_code"] = code
        return response(rpc_id, {"content": [{"type": "text",
                                           "text": canonical_json(envelope).decode("utf-8")}],
                                 "structuredContent": envelope, "isError": code is not None})

    def handle(self, request):
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
            return error(None, -32600, "INVALID_REQUEST")
        if set(request) - {"jsonrpc", "id", "method", "params"}:
            return error(None, -32600, "INVALID_REQUEST")
        method = request.get("method")
        rpc_id = request.get("id")
        notification = "id" not in request
        if not isinstance(method, str):
            return error(None, -32600, "INVALID_REQUEST")
        if notification:
            if method == "notifications/initialized" and self.negotiated:
                self.initialized = True
            return None
        if not (type(rpc_id) is int or (type(rpc_id) is str and 0 < len(rpc_id) <= 64)):
            return error(None, -32600, "INVALID_REQUEST")
        if rpc_id in self.seen_ids or len(self.seen_ids) >= 512:
            return error(rpc_id, -32600, "REPLAY_OR_REQUEST_LIMIT")
        self.seen_ids.add(rpc_id)
        try:
            self.session.claims()
        except ToolError:
            return error(rpc_id, -32001, "ACCESS_DENIED")
        params = request.get("params", {})
        if not isinstance(params, dict):
            return error(rpc_id, -32602, "INPUT_SCHEMA")
        if method == "initialize":
            if self.negotiated or not isinstance(params.get("protocolVersion"), str):
                return error(rpc_id, -32602, "INPUT_SCHEMA")
            self.negotiated = True
            return response(rpc_id, {"protocolVersion": PROTOCOL_VERSION,
                                     "capabilities": {"tools": {"listChanged": False}},
                                     "serverInfo": {"name": "transport-p1", "version": "1.0.0"}})
        if method == "ping":
            return response(rpc_id, {})
        if not self.initialized:
            return error(rpc_id, -32002, "NOT_INITIALIZED")
        if method == "tools/list":
            if params:
                return error(rpc_id, -32602, "INPUT_SCHEMA")
            allowed = self.session.claims().operations
            return response(rpc_id, {"tools": [
                {field: description[field] for field in ("name", "description", "inputSchema", "outputSchema")}
                for name, description in self.descriptions.items() if name in allowed
            ]})
        if method != "tools/call":
            return error(rpc_id, -32601, "METHOD_NOT_FOUND")
        if set(params) != {"name", "arguments"} or not isinstance(params["name"], str):
            return error(rpc_id, -32602, "INPUT_SCHEMA")
        tool = params["name"]
        # Denials never echo a caller-chosen unknown tool name.
        if len(tool) > 64 or tool not in INPUT_MODELS:
            return self._tool_response(rpc_id, "ACCESS_DENIED", "unknown")
        self.call_count += 1
        if self.call_count > 256:
            return self._tool_response(rpc_id, "CALL_LIMIT", tool)
        try:
            self.session.authorize(tool)
            if not isinstance(params["arguments"], dict):
                raise ToolError("INPUT_SCHEMA")
            args = INPUT_MODELS[tool].model_validate(params["arguments"])
            if tool == "planning_snapshot_get":
                result = planning_snapshot_get(args, self.store, self.session)
            elif tool == "geocode_address":
                result = geocode_address(args, self.catalog, self.session)
            elif tool == "routing_solve":
                result = routing_solve(args, self.store, self.session)
            else:
                raise ToolError("ACCESS_DENIED")
            try:
                checked = OUTPUT_MODELS[tool].model_validate_json(canonical_json(result))
            except ValidationError:
                raise ToolError("INVALID_OUTPUT") from None
            self.session.authorize(tool)
            return self._tool_response(rpc_id, None, tool, checked.model_dump(mode="json"))
        except ValidationError:
            return self._tool_response(rpc_id, "INPUT_SCHEMA", tool)
        except ToolError as exc:
            try:
                return self._tool_response(rpc_id, exc.code, tool)
            except ToolError:
                return error(rpc_id, -32001, "ACCESS_DENIED")
        except Exception:
            return self._tool_response(rpc_id, "INTERNAL_ERROR", tool)


def _bootstrap(fd: int) -> Bootstrap:
    with os.fdopen(fd, "rb") as stream:
        raw = stream.read(MAX_BOOTSTRAP_BYTES + 1)
    if len(raw) > MAX_BOOTSTRAP_BYTES:
        raise ToolError("ACCESS_DENIED")
    return Bootstrap.model_validate(decode_json(raw))


def serve(fd: int) -> int:
    try:
        server = MCPServer(_bootstrap(fd))
    except Exception:
        return 2
    for _ in range(512):
        line = sys.stdin.buffer.readline(MAX_MESSAGE_BYTES + 1)
        if not line:
            return 0
        if len(line) > MAX_MESSAGE_BYTES:
            return 2
        try:
            value = server.handle(decode_json(line))
        except (ValueError, UnicodeError, RecursionError):
            value = error(None, -32700, "PARSE_ERROR")
        except Exception:
            return 2
        if value is not None:
            raw = canonical_json(value)
            if len(raw) > MAX_MESSAGE_BYTES:
                return 2
            sys.stdout.buffer.write(raw + b"\n")
            sys.stdout.buffer.flush()
    return 0


def main():
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--context-fd", type=int)
    group.add_argument("--context-handle", type=int)
    args = parser.parse_args()
    if args.context_handle is not None:
        if os.name != "nt":
            return 2
        import msvcrt
        fd = msvcrt.open_osfhandle(args.context_handle, os.O_RDONLY | os.O_BINARY)
    else:
        fd = args.context_fd
    if fd is None or fd <= 2:
        return 2
    return serve(fd)


if __name__ == "__main__":
    raise SystemExit(main())
