"""Один закрытый для публикации каталог на запуск."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from uuid import uuid4

from mcp_servers.schemas import canonical_json


class Run:
    def __init__(self, root: Path, notify: Callable[[dict], None] | None = None):
        self.id = "run-" + uuid4().hex
        self.path = root / self.id
        self.path.mkdir(parents=True, exist_ok=False)
        self.sequence = 0
        self.notify = notify
        self.actor = "service"
        self.fallbacks = []

    def save(self, name: str, data) -> None:
        # Отдельные файлы фактов создаются однократно. Имена назначает приложение.
        with (self.path / name).open("xb") as out:
            out.write(canonical_json(data))

    def event(self, event: str, **details) -> None:
        self.sequence += 1
        if event == "fallback_entered":
            self.fallbacks.append(details["code"])
        details.setdefault("actor", self.actor)
        details.setdefault("object_id", details.get("position") or details.get("snapshot_id") or self.id)
        details.setdefault("status", "error" if "error_code" in details else "ok")
        entry = dict(schema_version=1, run_id=self.id, event_id=f"EV-{self.sequence:04}",
                     ts=datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                     event=event, **details)
        with (self.path / "audit_log.jsonl").open("a", encoding="utf8") as out:
            out.write(json.dumps(entry, ensure_ascii=False, allow_nan=False) + "\n")
        if self.notify:
            self.notify(entry)
