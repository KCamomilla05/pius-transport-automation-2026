"""Server-side local capability checks. Nothing here is an MCP write operation."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Annotated, Literal

from pydantic import Field

from .schemas import ASCII_ID, Hash, StrictModel, canonical_json

P1_TOOLS = frozenset({"planning_snapshot_get", "geocode_address", "routing_solve"})


class ToolError(Exception):
    """Fixed codes only: never serialize arbitrary exception text to the caller."""
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class Claims(StrictModel):
    issuer: Literal["trusted-launcher"]
    audience: Literal["transport-mcp"]
    run_id: ASCII_ID
    scope: ASCII_ID
    profile: Literal["P1"]
    operations: Annotated[list[str], Field(max_length=3)]
    snapshots: Annotated[dict[ASCII_ID, Hash], Field(max_length=4)]
    issued_at: int
    expires_at: int
    nonce: ASCII_ID


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(data: str) -> bytes:
    return base64.b64decode(data + "=" * (-len(data) % 4), altchars=b"-_", validate=True)


def issue_context(*, run_id: str, scope: str, snapshots: dict[str, str],
                  operations: list[str] | None = None, ttl_seconds: int = 60) -> tuple[bytes, str]:
    """Trusted launcher only; transfer returned key/token over inherited descriptor."""
    if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= 60:
        raise ValueError("invalid TTL")
    requested = sorted(P1_TOOLS) if operations is None else operations
    if not set(requested) <= P1_TOOLS:
        raise ValueError("invalid operation grant")
    now = int(time.time())
    claims = Claims(issuer="trusted-launcher", audience="transport-mcp", run_id=run_id,
                    scope=scope, profile="P1", operations=requested, snapshots=snapshots,
                    issued_at=now, expires_at=now + ttl_seconds, nonce=secrets.token_hex(16))
    key = secrets.token_bytes(32)
    payload = _b64(canonical_json(claims))
    signature = hmac.new(key, payload.encode("ascii"), hashlib.sha256).digest()
    return key, payload + "." + _b64(signature)


class Session:
    def __init__(self, key: bytes, token: str):
        if len(key) != 32:
            raise ToolError("ACCESS_DENIED")
        self._key = key
        self._token = token
        self.claims()  # fail closed at channel start

    def claims(self) -> Claims:
        try:
            if len(self._token) > 8192:
                raise ValueError
            payload, signature = self._token.split(".")
            expected = hmac.new(self._key, payload.encode("ascii"), hashlib.sha256).digest()
            if not hmac.compare_digest(expected, _unb64(signature)):
                raise ValueError
            claims = Claims.model_validate_json(_unb64(payload))
            now = int(time.time())
            if not (claims.issued_at <= now < claims.expires_at <= claims.issued_at + 60):
                raise ValueError
            if len(claims.operations) != len(set(claims.operations)) or not set(claims.operations) <= P1_TOOLS:
                raise ValueError
            return claims
        except Exception:
            raise ToolError("ACCESS_DENIED") from None

    def authorize(self, tool: str, *, scope: str | None = None,
                  snapshot_id: str | None = None, snapshot_sha256: str | None = None) -> Claims:
        claims = self.claims()
        if tool not in P1_TOOLS or tool not in claims.operations:
            raise ToolError("ACCESS_DENIED")
        if scope is not None and scope != claims.scope:
            raise ToolError("ACCESS_DENIED")
        if snapshot_id is not None and (snapshot_id not in claims.snapshots or claims.snapshots[snapshot_id] != snapshot_sha256):
            raise ToolError("ACCESS_DENIED")
        return claims
