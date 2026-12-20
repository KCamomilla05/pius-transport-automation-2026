"""Показ двух карточек. Воспроизведение записанных ответов, автоматизированный выбор, без выдачи."""
import json
from pathlib import Path
import sys
import time
import tkinter as tk
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gui
from harness import extraction

ARCHIVE = gui.SHORT_DEMO.parent / "output" / "2.6.2" / "results.json"


def replay(archive: Path, output: Path) -> None:
    data = json.loads(archive.read_bytes())
    # Используются только два сохранённых ответа. Реестр, MCP, решатель и М2 настоящие.
    records = {k: v for batch in data["batches"] for k, v in batch["records"].items()}
    keys = ["supply-З-101-1", "sales-З-141-1"]
    cases = json.loads((gui.SHORT_DEMO.parent / "reference/ai02-draft.json").read_bytes())["cases"]
    by_text = {x["comment"]: records[k]["raw_answer"] for k in keys for x in cases
               if f"{x['source']}-{x['order']}-1" == k}

    def fixture(item_id, text, timeout):
        return by_text[text], {}

    root = tk.Tk()
    root.withdraw()
    try:
        app = gui.App(root, output, actor="scripted_replay")
        root.report_callback_exception = lambda typ, exc, tb: sys.exit(str(exc))
        app.short.invoke()
        assert app.directory == gui.SHORT_DEMO
        seen = []
        with patch.object(extraction, "ask", side_effect=fixture) as calls, \
                patch.object(gui.messagebox, "showerror", side_effect=RuntimeError("Ошибка интерфейса")):
            app.begin.invoke()
            deadline = time.monotonic() + 90
            while app.busy and time.monotonic() < deadline:
                root.update()
                if app.waiting:
                    key = app.order.position_id
                    seen.append(key)
                    assert list(app.offer.issues) == records[key]["codes"]
                    if key == keys[0]:
                        assert app.confirm_offer.instate(["!disabled"])
                        assert [field.get() for field in app.entries] == ["12:00-14:00", "2 6", "liftgate"]
                        app.edit_offer.invoke()
                        assert app.entries[0].master.master.master.winfo_manager() == "pack"
                        app.edit_offer.invoke()
                        app.confirm_offer.invoke()
                    else:
                        assert app.offer.issues == ("TIME_CONFLICT",)
                        assert app.confirm_offer.instate(["disabled"])
                        app.confirm_offer.invoke()
                        assert app.waiting
                        app.respond("defer")
                time.sleep(0.03)
            assert calls.call_count == 2 and not app.busy and seen == keys
        session = app.session
        assert session.status == "pending" and session.check.valid
        assert len(session.snapshot.payload.orders) == 1 and len(session.omitted) == 1
        assert not session.plan.unassigned
        assert not list(session.run.path.glob("*-decision.json"))
        print("Проверено", seen, session.status, session.run.path, flush=True)
    finally:
        root.destroy()


if __name__ == "__main__":
    replay(Path(sys.argv[1]) if len(sys.argv)>1 else ARCHIVE, gui.ROOT / "runs" / "checks")
