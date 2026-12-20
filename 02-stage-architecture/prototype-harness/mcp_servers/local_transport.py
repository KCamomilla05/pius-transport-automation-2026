"""Trusted launcher helper for the P1 harness/MCP client.

Returns a binary stdio subprocess; the caller owns the communication/deadline
logic and must close stdin, terminate if necessary, and reap it after a run.
Only synthetic scoped data is passed, not environment secrets or comments.
"""
from __future__ import annotations

import os
import subprocess
import sys
from threading import Timer
from pathlib import Path

from .schemas import GeocodeEntry, Snapshot, canonical_json
from .security import issue_context
from .stdio_server import Bootstrap, MAX_BOOTSTRAP_BYTES

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def launch_stdio(*, run_id: str, scope: str, snapshots: list[Snapshot],
                 geocodes: list[GeocodeEntry], operations: list[str] | None = None,
                 ttl_seconds: int = 60) -> subprocess.Popen:
    key, token = issue_context(run_id=run_id, scope=scope,
                               snapshots={s.payload.snapshot_id: s.sha256 for s in snapshots},
                               operations=operations, ttl_seconds=ttl_seconds)
    bootstrap = Bootstrap(key_hex=key.hex(), token=token, snapshots=snapshots, geocodes=geocodes)
    raw = canonical_json(bootstrap)
    if len(raw) > MAX_BOOTSTRAP_BYTES:
        raise ValueError("bootstrap too large")
    child_env = {name: os.environ[name] for name in
                 ("PATH", "SystemRoot", "SYSTEMROOT", "WINDIR", "TMP", "TEMP", "TMPDIR", "HOME")
                 if name in os.environ}
    child_env.update({"PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1",
                      "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1"})
    fd_read, fd_write = os.pipe()
    process = None
    try:
        base = [sys.executable, "-m", "mcp_servers.stdio_server"]
        common = dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                      stderr=subprocess.DEVNULL, cwd=PROJECT_ROOT, env=child_env, close_fds=True)
        if os.name == "nt":
            import msvcrt
            handle = msvcrt.get_osfhandle(fd_read)
            os.set_handle_inheritable(handle, True)
            startup = subprocess.STARTUPINFO()
            startup.lpAttributeList = {"handle_list": [handle]}
            try:
                process = subprocess.Popen(base + ["--context-handle", str(handle)],
                                           startupinfo=startup, **common)
            finally:
                os.set_handle_inheritable(handle, False)
        else:
            process = subprocess.Popen(base + ["--context-fd", str(fd_read)],
                                       pass_fds=(fd_read,), **common)
        os.close(fd_read)
        fd_read = -1
        # The trusted context may exceed pipe capacity before the child is ready.
        timer = Timer(20, process.kill)
        timer.start()
        try:
            with os.fdopen(fd_write, "wb") as stream:
                fd_write = -1
                stream.write(raw)
        finally:
            timer.cancel()
        return process
    except Exception:
        if process is not None:
            process.kill()
            process.communicate()
        raise
    finally:
        if fd_read >= 0:
            os.close(fd_read)
        if fd_write >= 0:
            os.close(fd_write)
