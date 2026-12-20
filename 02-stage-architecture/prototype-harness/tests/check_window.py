"""Отдельная проверка Tkinter. Только встроенный пример, решения имитирует сценарий."""
import argparse
import json
from pathlib import Path
import sys
import time
import tkinter as tk

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gui


def test_run(mode, output):
    root = tk.Tk()
    root.withdraw()
    app = gui.App(root, output, actor="scripted_input")
    app.manual.set(mode=="manual")
    app.reserve.set(mode=="reserve")
    def fail(*a,**kw):
        print("ERROR",a,kw)
        raise RuntimeError(str(a))
    gui.messagebox.showerror=fail
    root.report_callback_exception=lambda typ,exc,tb:sys.exit(str(exc))
    app.begin.invoke()
    deadline=time.monotonic()+200
    seen=[]
    while app.busy and time.monotonic()<deadline:
        root.update()
        if app.waiting:
            print("review", app.order.order_id,app.offer.issues,flush=True)
            seen.append(app.order.order_id)
            if app.order.order_id=="З-08":
                if app.offer.candidate:
                    app.confirm_offer.invoke()
                else:
                    app.edit_offer.invoke()
                    app.entries[0].delete(0,"end")
                    app.entries[0].insert(0,"11:00-12:00")
                    app.entries[2].insert(0,"liftgate")
                    app.apply_fields.invoke()
            else:
                app.respond("excel")
        time.sleep(0.03)
    assert len(seen)==5 and not app.busy
    s=app.session
    responses = json.loads((s.run.path / "extraction.json").read_bytes())
    count = sum("raw_answer" in item for item in responses.values())
    assert count == (5 if mode == "hybrid" else 0), "Проверьте доступность Ollama и модели"
    print("results",s.status,s.run.path,flush=True)
    expected_price = 1696000 if mode=="reserve" else 1640000
    assert s.status=="pending" and s.plan.total_cost_kopecks==expected_price
    if mode == "reserve":
        assert s.run.fallbacks == ["LOCAL_REQUEST"]
    assert len(s.omitted)==1 and len(s.plan.unassigned)==1
    root.update_idletasks()
    print("geometry",root.winfo_reqwidth(),root.winfo_reqheight())
    for idx in range(1, len(gui.ROLES)):
        app.role.current(idx)
        app.permissions()
        assert app.approve.instate(["disabled"]) and app.reject.instate(["disabled"])
    app.role.current(0)
    app.permissions()
    gui.messagebox.askyesno=lambda *a,**kw:False
    app.approve.invoke()
    assert s.status=="pending"
    if mode=="manual":
        for key in ("sales-З-11-1","sales-З-12-1","sales-З-13-1"):
            app.edit_tree.selection_set(key)
            app.move(0)
        assert app.dirty and app.approve.instate(["disabled"])
        app.save_edit.invoke()
        print("blocked",s.status,s.check.issues,flush=True)
        assert s.version==2 and s.status=="blocked" and app.approve.instate(["disabled"])
        gui.simpledialog.askstring=lambda *a,**kw:"Учебная проверка превышения лимита"
        app.reject.invoke()
        assert s.status=="rejected"
    else:
        gui.messagebox.askyesno=lambda *a,**kw:True
        app.approve.invoke()
        assert s.status=="approved"
    assert app.approve.instate(["disabled"]) and app.reject.instate(["disabled"])
    print("done",s.status, s.version, flush=True)
    record = json.loads((s.run.path / f"{s.prefix}-decision.json").read_bytes())
    assert record["actor"] == "scripted_input" and record["sent"] == 0
    app.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["manual", "hybrid", "reserve"])
    parser.add_argument("--output", type=Path, default=gui.ROOT / "runs" / "checks")
    options = parser.parse_args()
    test_run(options.mode, options.output)
