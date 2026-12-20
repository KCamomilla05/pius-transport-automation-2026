"""Read-only projection of an M1 snapshot. The server stores canonical bytes."""
from __future__ import annotations

import hashlib

from .schemas import Snapshot, SnapshotPayload, SnapshotGetInput, canonical_json
from .security import Session, ToolError


def make_snapshot(payload: SnapshotPayload) -> Snapshot:
    # Validate again: model_copy(update=...) alone does not validate Pydantic data.
    verified = SnapshotPayload.model_validate_json(canonical_json(payload))
    return Snapshot(payload=verified, sha256=hashlib.sha256(canonical_json(verified)).hexdigest())


class SnapshotStore:
    """Immutable per-channel trusted copy; no write method is exposed to MCP."""
    def __init__(self, snapshots: list[Snapshot]):
        if len(snapshots) > 4:
            raise ValueError("snapshot store limit")
        self._by_id: dict[str, bytes] = {}
        self._by_key: dict[tuple[str, str, int], str] = {}
        for snapshot in snapshots:
            checked = Snapshot.model_validate_json(canonical_json(snapshot))
            payload = checked.payload
            key = (payload.planning_date, payload.scope, payload.snapshot_version)
            if payload.snapshot_id in self._by_id or key in self._by_key:
                raise ValueError("duplicate snapshot")
            self._by_id[payload.snapshot_id] = canonical_json(checked)
            self._by_key[key] = payload.snapshot_id

    def _read(self, snapshot_id: str) -> Snapshot:
        if snapshot_id not in self._by_id:
            raise ToolError("ACCESS_DENIED")
        return Snapshot.model_validate_json(self._by_id[snapshot_id])

    def for_solver(self, snapshot_id: str, session: Session) -> Snapshot:
        session.authorize("routing_solve")
        snapshot = self._read(snapshot_id)
        session.authorize("routing_solve", scope=snapshot.payload.scope,
                          snapshot_id=snapshot_id, snapshot_sha256=snapshot.sha256)
        return snapshot

    def get(self, args: SnapshotGetInput, session: Session) -> Snapshot:
        session.authorize("planning_snapshot_get", scope=args.scope)
        key = (args.planning_date, args.scope, args.snapshot_version)
        snapshot_id = self._by_key.get(key)
        if snapshot_id is None:
            raise ToolError("ACCESS_DENIED")
        snapshot = self._read(snapshot_id)
        session.authorize("planning_snapshot_get", scope=args.scope,
                          snapshot_id=snapshot_id, snapshot_sha256=snapshot.sha256)
        return snapshot


def planning_snapshot_get(args: SnapshotGetInput, store: SnapshotStore, session: Session) -> Snapshot:
    return store.get(args, session)
