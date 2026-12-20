"""Одно окно P1. Только главный поток работает с Tk."""
from __future__ import annotations

import os
from pathlib import Path
from queue import Empty, Queue
from tempfile import TemporaryDirectory
from threading import Thread
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from tkinter.scrolledtext import ScrolledText

from data.generate_sample_data import generate_sample_data
from harness.audit import Run
from harness.draft import assignments
from harness.import_excel import ImportFailure
from harness.pipeline import Decision
from harness.normalize import minutes
from harness.report import STATES, clock, executor, rub
from harness.session import MANAGER, Refused, Session
from main import REASONS
from mcp_servers.schemas import Order, Temperature, Window
from mcp_servers.security import ToolError

ROOT = Path(__file__).resolve().parent
SHORT_DEMO = ROOT.parent / "experiments" / "2.6" / "demo"
EQUIPMENT = {"liftgate": "гидроборт", "refrigerator": "рефрижератор"}
NAVY, INK, MUTED, TEAL, BG, RED = "#112b45", "#172f43", "#465e73", "#086958", "#f0f4f7", "#a33523"
ROLES = {"Менеджер по планированию": MANAGER, "Менеджер по транспорту": "transport_manager",
         "Руководитель отдела": "head", "Менеджер по ТО и ремонту": "maintenance",
         "Водитель": "driver", "Механик": "mechanic"}
DENIAL = {"ROLE_DENIED": "Решение доступно только менеджеру по планированию.",
          "NOT_OPEN": "Версия уже закрыта.", "STALE_VERSION": "Сменился черновик.",
          "INPUT_CHANGED": "Изменились реестры или данные парка. Выполните новый расчёт.",
          "ARTIFACT_CHANGED": "Изменились сохранённые данные. Выполните новый расчёт.",
          "FILE_UNAVAILABLE": "Недоступен файл расчёта. Проверьте папку.",
          "REASON_REQUIRED": "Укажите причину отклонения от 1 до 500 символов.",
          "M2_BLOCKED": "М2 обнаружил нарушения. Исправьте черновик.",
          "REPORT_MISMATCH": "Отчёт потерял актуальность. Выполните новый расчёт."}


def label(parent, text, size=10, color=INK, bold=False, **opts):
    return tk.Label(parent, text=text, bg=parent.cget("bg"), fg=color, anchor="w",
                    font=("Segoe UI", size, "bold" if bold else "normal"), **opts)


def button(parent, text, command, accent=False):
    return ttk.Button(parent, text=text, command=command, style="Primary.TButton" if accent else "TButton")


def row(parent, bg="white", **kwargs):
    box = tk.Frame(parent, bg=bg)
    box.pack(fill="x", **kwargs)
    return box


def describe_fields(order: Order) -> str:
    w, t = order.window, order.temperature
    equipment = ", ".join(EQUIPMENT[item] for item in order.equipment) or "не задано"
    return (f"{clock(w.start_min)}–{clock(w.end_min)}     {t.min_c:+}…{t.max_c:+} °C\n"
            f"Оснащение — {equipment}")


class App:
    def __init__(self, root: tk.Tk, output=ROOT / "runs", actor="planning_manager_demo"):
        self.root, self.output, self.actor = root, output, actor
        root.title("План перевозок • Транспортный отдел")
        root.geometry(f"{min(1120, root.winfo_screenwidth()-32)}x{min(790, root.winfo_screenheight()-80)}")
        root.minsize(880, 610)
        root.configure(bg=BG)
        self.temp = TemporaryDirectory(prefix="pius-p1-")
        self.example = Path(self.temp.name)
        generate_sample_data(self.example)
        self.directory = self.example
        self.manual = tk.BooleanVar(root)
        self.reserve = tk.BooleanVar(root)
        self.queue, self.responses = Queue(), Queue()
        self.busy = self.waiting = False
        self.session = None
        root.protocol("WM_DELETE_WINDOW", self.close)
        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure(".", font=("Segoe UI", 10))
        style.configure("TButton", background="#e4edf3", borderwidth=0, foreground=INK, padding=(12, 7))
        style.map("TButton", background=[("active", "#d4e1ed")])
        style.configure("Primary.TButton", background=TEAL, foreground="white", font=("Segoe UI", 10, "bold"))
        style.map("Primary.TButton", background=[("disabled", "#d1dbe2"), ("active", "#095947")],
                  foreground=[("disabled", "#637588"), ("!disabled", "white")])
        style.configure("Treeview", rowheight=27, background="white", fieldbackground="white", foreground=INK)
        style.map("Treeview", background=[("selected", "#d6eeea")], foreground=[("selected", INK)])
        style.configure("Treeview.Heading", background="#e7edf2", foreground=INK, padding=5)
        style.configure("TNotebook", background=BG, borderwidth=0)
        style.configure("TNotebook.Tab", padding=(18, 7))
        style.map("TNotebook.Tab", background=[("selected", "white")])
        style.configure("TCheckbutton", background="white")
        top = row(root, NAVY)
        label(top, "План перевозок", 17, "white", True).pack(side="left", padx=20, pady=12)
        label(top, "P1   /   Транспортный отдел", 10, "#afcddd").pack(side="left")
        self.role = ttk.Combobox(top, values=list(ROLES), state="readonly", width=29)
        self.role.current(0)
        self.role.pack(side="right", padx=(6, 20))
        self.role.bind("<<ComboboxSelected>>", lambda _: self.permissions())
        label(top, "Учебная роль", 9, "#afcddd").pack(side="right")
        source = row(root)
        self.begin = button(source, "Начать расчёт", self.start, True)
        self.begin.pack(side="right", padx=16)
        self.no_llm = ttk.Checkbutton(source, text="Без Qwen", variable=self.manual)
        self.no_llm.pack(side="right", padx=8)
        self.local = ttk.Checkbutton(source, text="Резерв М1", variable=self.reserve)
        self.local.pack(side="right", padx=4)
        self.choose = button(source, "Папка Excel", self.browse)
        self.choose.pack(side="left", padx=(20, 6), pady=10)
        self.demo = button(source, "15 заявок", lambda: self.select(self.example))
        self.demo.pack(side="left")
        self.short = button(source, "2 заявки", lambda: self.select(SHORT_DEMO))
        if self.actor != "participant" and SHORT_DEMO.is_dir():
            self.short.pack(side="left", padx=6)
        self.source = label(source, "Учебные реестры · 15 позиций", 10, MUTED)
        self.source.pack(side="left", padx=12)
        self.body = tk.Frame(root, bg=BG)
        self.body.pack(fill="both", expand=True, padx=20, pady=14)
        self.welcome()
        root.after(80, self.poll)

    def clear(self):
        for child in self.body.winfo_children():
            child.destroy()

    def welcome(self):
        self.clear()
        panel = tk.Frame(self.body, bg="white", padx=30, pady=24)
        panel.pack(fill="both", expand=True)
        label(panel, "ПОДГОТОВКА ПЛАНА", 10, TEAL, True).pack(anchor="w")
        label(panel, "Снабжение и сбыт", 21, INK, True).pack(anchor="w", pady=(3, 12))
        for num, title, text in [
            ("01", "Выберите данные", "Для короткого показа выберите «2 заявки». Для проверки лимитов используйте «15 заявок». Можно выбрать свою папку Excel."),
            ("02", "Проверьте комментарии", "Сверьте каждое предложение с источником. Без подтверждения строка останется на уточнении."),
            ("03", "Примите решение", "Изучите рейсы, ограничения М2 и отчёт AI-04. Правка создаст новую версию. Задания не отправляются.")]:
            line = row(panel, pady=8)
            label(line, num, 13, TEAL, True).pack(side="left", padx=(0, 18))
            label(line, title, 12, INK, True).pack(anchor="w")
            label(line, text, 10, MUTED, wraplength=730, justify="left").pack(anchor="w")
        label(panel, "Только обезличенные учебные данные   /   Локальный запуск", 10, MUTED).pack(anchor="w", pady=12)

    def browse(self):
        folder = filedialog.askdirectory(parent=self.root, title="Реестры снабжения, сбыта и справочник парка")
        if folder:
            self.select(Path(folder))

    def select(self, directory):
        if self.busy:
            return
        self.directory = directory
        self.source.config(text={self.example: "Учебные реестры · 15 позиций",
                                 SHORT_DEMO: "З-101 и З-141"}.get(directory, "…" + str(directory)[-30:]))
        self.session = None
        self.welcome()

    def permissions(self):
        allowed = ROLES.get(self.role.get()) == MANAGER and not self.busy
        self.begin.config(state="normal" if allowed else "disabled")
        for widget in (self.demo, self.short, self.choose, self.no_llm, self.local):
            widget.config(state="disabled" if self.busy else "normal")
        self.role.config(state="disabled" if self.busy else "readonly")
        if self.session and not self.busy and self.session.status in STATES:
            live = allowed and self.session.status in ("blocked", "pending")
            self.approve.config(state="normal" if live and self.session.status == "pending" and not self.dirty else "disabled")
            self.reject.config(state="normal" if live and not self.dirty else "disabled")
            self.save_edit.config(state="normal" if live and self.dirty else "disabled")
            for widget in self.edit_buttons:
                widget.config(state="normal" if live else "disabled")

    def start(self):
        if self.busy or ROLES.get(self.role.get()) != MANAGER:
            return
        self.busy = True
        self.permissions()
        self.clear()
        self.progress = label(self.body, "Импорт двух реестров…", 15, TEAL, True)
        self.progress.pack(anchor="w", pady=(4, 12))
        self.bar = ttk.Progressbar(self.body, mode="indeterminate")
        self.bar.pack(fill="x")
        self.bar.start(15)
        self.card = tk.Frame(self.body, bg=BG)
        self.card.pack(fill="both", expand=True, pady=10)
        self.responses = Queue()
        self.session = None
        manual = self.manual.get()
        reserve = self.reserve.get()

        def review(pos, order, offer):
            self.queue.put(("review", (pos, order, offer)))
            return self.responses.get()

        def worker():
            try:
                run = Run(self.output, lambda e: self.queue.put(("event", e)))
                session = Session(self.directory, run, self.actor)
                session.calculate(manual=manual, review=review, reserve=reserve)
                self.queue.put(("result", session))
            except Exception as exc:
                code = exc.code if isinstance(exc, ToolError) else type(exc).__name__
                message = str(exc) if isinstance(exc, (ImportFailure, FileNotFoundError, Refused)) else code
                self.queue.put(("failure", message))
        Thread(target=worker, daemon=True).start()

    def poll(self):
        try:
            while True:
                tag, payload = self.queue.get_nowait()
                if tag == "event":
                    e = payload
                    if e["event"] == "extraction_started":
                        self.progress.config(text=f"Qwen   /   Разбор комментария {e['position']}")
                    elif e["event"] == "fallback_entered":
                        self.progress.config(text=f"Резервный режим   /   {e['code']}")
                    elif e["event"] == "snapshot_created":
                        self.progress.config(text=f"Расчёт маршрутов   /   {e['accepted']} позиций")
                    elif e["event"] == "import_result":
                        self.progress.config(text=f"Проверка адресов   /   {e['positions']} позиций")
                elif tag == "review":
                    self.review(*payload)
                elif tag == "failure":
                    self.busy = False
                    self.welcome()
                    self.permissions()
                    messagebox.showerror("Расчёт остановлен", DENIAL.get(payload, payload), parent=self.root)
                elif tag == "result":
                    self.busy, self.session = False, payload
                    self.results()
        except Empty:
            pass
        finally:
            self.root.after(80, self.poll)

    def review(self, pos, order, offer):
        self.waiting = True
        self.order, self.offer = order, offer
        self.bar.stop()
        self.progress.config(text=f"Проверка условий    /    {pos.order_id}    /    {pos.ref}")
        panel = tk.Frame(self.card, bg="white", padx=18, pady=12)
        panel.pack(fill="both", expand=True)
        # Кнопки остаются видимыми даже при длинном комментарии и малой высоте окна.
        tools = tk.Frame(panel, bg="white")
        tools.pack(side="bottom", fill="x", pady=(6, 0))
        box = ScrolledText(panel, height=3, font=("Segoe UI", 11), wrap="word", relief="flat", fg=INK)
        box.pack(fill="both", expand=True)
        box.tag_configure("heading", foreground=TEAL, font=("Segoe UI", 10, "bold"))
        box.insert("end", f"{pos.counterparty}    /    {order.mass_kg} кг\n", "heading")
        box.insert("end", f"«{pos.comment}»\n")
        if offer.quotes:
            box.insert("end", "Цитаты Qwen    ", "heading")
            box.insert("end", "    ".join(f"«{q.evidence}»" for q in offer.quotes))
        box.configure(state="disabled")
        comparison = row(tools)
        comparison.columnconfigure((0, 1), weight=1, uniform="values")
        for col, (name, value, bg, color) in enumerate((
                ("Исходные поля Excel", describe_fields(order), "#edf3f8", NAVY),
                ("Предложение системы", describe_fields(offer.candidate) if offer.candidate
                 else "Нет готового предложения.\nСверьте условия с источником.",
                 "#e2f5ee" if offer.candidate else "#fff2df", TEAL if offer.candidate else "#814904"))):
            part = tk.Frame(comparison, bg=bg, padx=10, pady=5)
            part.grid(row=0, column=col, sticky="nsew", padx=(0, 4))
            label(part, name, 10, color, True).pack(anchor="w")
            label(part, value, 10, color, justify="left").pack(anchor="w")
        reason = " ".join(REASONS.get(c, f"Нужна ручная проверка ({c})") for c in offer.issues)
        label(tools, reason, 10, MUTED, wraplength=770, justify="left").pack(anchor="w", pady=4)
        line = row(tools)
        self.confirm_offer = button(line, "Принять предложение", lambda: self.respond("confirm"), True)
        self.confirm_offer.pack(side="left", padx=(0, 8))
        if not offer.candidate:
            self.confirm_offer.configure(state="disabled")
        button(line, "Оставить Excel", lambda: self.respond("excel")).pack(side="left", padx=(0, 8))
        button(line, "Отложить", lambda: self.respond("defer")).pack(side="left")
        manual = tk.Frame(tools, bg="white")
        def toggle():
            if manual.winfo_manager():
                manual.pack_forget()
                self.edit_offer.configure(text="Уточнить вручную")
            else:
                manual.pack(fill="x", pady=(5, 0))
                self.edit_offer.configure(text="Скрыть ввод")
                self.entries[0].focus_set()
        self.edit_offer = button(line, "Уточнить вручную", toggle)
        self.edit_offer.pack(side="right")
        fields = row(manual)
        initial_order = offer.candidate or order
        w, t = initial_order.window, initial_order.temperature
        extra = " ".join(item for item in initial_order.equipment if item not in order.equipment)
        self.entries = []
        for title, initial in (("Окно   ЧЧ:ММ-ЧЧ:ММ", f"{clock(w.start_min)}-{clock(w.end_min)}"),
                               ("Температура   от / до, °C", f"{t.min_c} {t.max_c}"),
                               ("Доп. оснащение   liftgate / refrigerator", extra)):
            field = tk.Frame(fields, bg="white")
            field.pack(side="left", fill="x", expand=True, padx=(0, 10))
            label(field, title, 9, MUTED).pack(anchor="w")
            entry = ttk.Entry(field)
            entry.insert(0, initial)
            entry.pack(fill="x", ipady=3)
            self.entries.append(entry)
        apply_row = row(manual, pady=(5, 0))
        label(apply_row, "Ручные изменения учитываются только при выборе «Применить ввод».", 9, MUTED).pack(side="left")
        self.apply_fields = button(apply_row, "Применить ввод", lambda: self.respond("correct"), True)
        self.apply_fields.pack(side="right")

    def respond(self, action):
        if not self.waiting or (action == "confirm" and not self.offer.candidate):
            return
        corrected = None
        if action == "correct":
            w, t, g = (entry.get().strip() for entry in self.entries)
            try:
                start, end = map(minutes, w.split("-"))
                low, high = map(int, t.split())
                corrected = Order.model_validate({**self.order.model_dump(),
                    "window": Window(start_min=start, end_min=end),
                    "temperature": Temperature(min_c=low, max_c=high),
                    "equipment": sorted(set(self.order.equipment + g.split()))})
            except ValueError:
                messagebox.showerror("Проверьте ввод", "Пример ввода   11:00-12:00   /   2 6   /   liftgate")
                return
        self.waiting = False
        for w in self.card.winfo_children():
            w.destroy()
        self.progress.config(text="Подготовка данных…")
        self.bar.start(15)
        self.responses.put(Decision(action, corrected))

    def close(self):
        if self.busy:
            messagebox.showinfo("Расчёт выполняется", "Дождитесь результата. Спорные позиции можно отложить.")
            return
        self.temp.cleanup()
        self.root.destroy()


    def results(self):
        self.clear()
        s = self.session
        self.dirty = False
        self.ticket = s.ticket
        data, plan = s.snapshot.payload, s.plan
        if s.run.fallbacks:
            label(self.body, "Резервный режим    /    " + ", ".join(s.run.fallbacks) +
                  "    /    " + plan.solver_version, 10, RED, True).pack(anchor="w", pady=(0, 5))
        self.groups = assignments(s.snapshot, plan)
        totals = row(self.body, BG, pady=(0, 10))
        for title, value in [
            ("Рабочая дата", data.planning_date),
            ("В снимке / импорт", f"{len(data.orders)} / {len(s.imported['positions'])}"),
            ("Назначено позиций", str(len(data.orders)-len(plan.unassigned))),
            ("Стоимость дня", rub(plan.total_cost_kopecks)),
            (f"М2   /   v{s.version:02d}", "Пройдена" if s.check.valid else "Блокировка")]:
            tile = tk.Frame(totals, bg="white", padx=13, pady=8)
            tile.pack(side="left", fill="both", expand=True, padx=(0, 4))
            label(tile, title, 9, MUTED).pack(anchor="w")
            label(tile, value, 13, TEAL if s.check.valid else RED, True).pack(anchor="w")
        foot = row(self.body, BG, side="bottom", pady=(9, 0))
        self.state_label = label(foot, f"v{s.version:02d}   ·   {STATES[s.status]}   ·   Отправок 0",
                                 10, TEAL if s.check.valid else RED, True)
        self.state_label.pack(side="left")
        self.approve = button(foot, "Утвердить", lambda: self.decide("approve"), True)
        self.approve.pack(side="right")
        self.reject = button(foot, "Отклонить", lambda: self.decide("reject"))
        self.reject.pack(side="right", padx=8)
        if os.name == "nt":
            button(foot, "Файлы расчёта", lambda: os.startfile(s.run.path)).pack(side="right")
        book = ttk.Notebook(self.body)
        book.pack(fill="both", expand=True)
        tabs = []
        for title in ("Рейсы и ограничения", "Отчёт AI-04", "Правка назначений"):
            page = tk.Frame(book, bg="white", padx=12, pady=10)
            book.add(page, text=title)
            tabs.append(page)
        overview, report, edit = tabs
        columns = [("Рейс", 62), ("Исполнитель", 185), ("Маршрут", 210), ("Мин", 50),
                   ("Пик, кг", 70), ("Точки", 55), ("Стоимость", 112)]
        tree = self.table(overview, columns, 3)
        prior = data.existing_trips
        res = {r.resource_id:r for r in data.resources}
        for t in [*prior, *plan.routes]:
            r = t if t in prior else res[t.resource_id]
            tree.insert("", "end", values=(t.trip_id, executor(r),
                        " → ".join(v.location_id for v in t.visits), t.end_min-t.start_min,
                        t.peak_mass_kg, t.city_visits, rub(t.cost_kopecks)))
        label(overview, "Контроль М2 и позиции без назначения", 11, INK, True).pack(anchor="w", pady=(10, 4))
        text = s.report.decode("utf8")
        control = text.split("02   КОНТРОЛЬ М2\n", 1)[1].split("03   РЕЙСЫ И УЧАСТКИ", 1)[0]
        notes = text.split("04   БЕЗ НАЗНАЧЕНИЯ И ЗАМЕЧАНИЯ ИМПОРТА\n", 1)[1]
        self.readonly(overview, control + notes)
        self.readonly(report, text)
        editbar = row(edit, pady=(0, 8))
        self.targets = {**{f"{r.trip_id} · {r.resource_id}": r.resource_id for r in data.resources},
                        "Без назначения": ""}
        self.dest = ttk.Combobox(editbar, values=list(self.targets), state="readonly", width=20)
        self.dest.current(0)
        self.dest.pack(side="left", padx=(0, 6))
        self.edit_buttons = []
        for title, delta in (("Перенести", 0), ("Выше", -1), ("Ниже", 1), ("Сбросить", None)):
            widget = button(editbar, title, lambda d=delta: self.move(d))
            widget.pack(side="left", padx=(0, 5))
            self.edit_buttons.append(widget)
        self.save_edit = button(editbar, "Проверить новую версию", self.save, True)
        self.save_edit.pack(side="right")
        label(edit, "Выберите позицию. Меняется порядок у контрагентов. Прежние рейсы закреплены.",
              10, MUTED).pack(anchor="w", pady=(0, 6))
        self.edit_tree = self.table(edit, [("Рейс", 170), ("Порядок", 70), ("Позиция", 190),
                                          ("Адрес", 90), ("Кг", 75), ("Окно", 114)], 5, expand=True)
        self.refresh_edit()
        self.permissions()

    @staticmethod
    def readonly(parent, content):
        box = ScrolledText(parent, height=4, font=("Segoe UI", 10), fg=INK, bg="#f6f9fb", spacing3=3,
                           wrap="word", relief="flat", padx=12, pady=8)
        box.pack(fill="both", expand=True)
        box.insert("1.0", content)
        box.config(state="disabled")

    @staticmethod
    def table(parent, columns, height, expand=False):
        frame = tk.Frame(parent, bg="white")
        frame.pack(fill="both" if expand else "x", expand=expand)
        ids = [title for title, _ in columns]
        tree = ttk.Treeview(frame, columns=ids, show="headings", height=height, selectmode="browse")
        for name, width in columns:
            tree.heading(name, text=name, anchor="w")
            tree.column(name, width=width, anchor="w")
        scroll = ttk.Scrollbar(frame, command=tree.yview)
        tree.config(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        tree.pack(fill="both", expand=True)
        return tree

    def refresh_edit(self):
        tree = self.edit_tree
        tree.delete(*tree.get_children())
        orders = {o.position_id:o for o in self.session.snapshot.payload.orders}
        for name, rid in self.targets.items():
            for n, key in enumerate(self.groups[rid], 1):
                o = orders[key]
                tree.insert("", "end", iid=key, values=(name, n if rid else "—", key, o.location_id, o.mass_kg,
                            f"{clock(o.window.start_min)}–{clock(o.window.end_min)}"))

    def move(self, delta):
        s = self.session
        previous = assignments(s.snapshot, s.plan)
        selection = self.edit_tree.selection()
        if delta is None:
            self.groups = previous
        elif selection:
            key = selection[0]
            src = next(group for group in self.groups.values() if key in group)
            if delta:
                idx = src.index(key)
                if 0 <= idx+delta < len(src):
                    src.insert(idx+delta, src.pop(idx))
            else:
                src.remove(key)
                self.groups[self.targets[self.dest.get()]].append(key)
        self.refresh_edit()
        if selection:
            self.edit_tree.selection_set(selection[0])
            self.edit_tree.see(selection[0])
        self.dirty = self.groups != previous
        self.state_label.config(text="Есть несохранённые изменения" if self.dirty else
                               f"v{s.version:02d}   ·   {STATES[s.status]}   ·   Отправок 0")
        self.permissions()

    def save(self):
        try:
            self.session.revise(self.groups, self.ticket, ROLES[self.role.get()])
        except (Refused, ValueError, OSError) as exc:
            messagebox.showerror("Правка не принята", DENIAL.get(str(exc), "Проверьте состав и длительность маршрута."))
            return
        self.results()

    def decide(self, action):
        s = self.session
        if self.dirty:
            return
        day = s.snapshot.payload
        summary = (f"{day.planning_date}   ·   v{s.version:02d}   ·   {rub(s.plan.total_cost_kopecks)}\n"
                   f"Прежних рейсов {len(day.existing_trips)}, новых {len(s.plan.routes)}.\n"
                   f"Без назначения {len(s.plan.unassigned)}, вне снимка {len(s.omitted)}.\n"
                   "Задания водителям и ТК не отправляются.")
        reason = ""
        if action == "approve":
            if not messagebox.askyesno("Утвердить версию плана?", summary, default="no", parent=self.root):
                action = "cancel"
        else:
            reason = simpledialog.askstring("Отклонить версию", summary + "\n\nПричина отклонения", parent=self.root)
            if reason is None:
                action = "cancel"
        try:
            s.decide(action, self.ticket, ROLES[self.role.get()], reason or "")
        except (Refused, OSError) as exc:
            messagebox.showerror("Решение не принято", DENIAL.get(str(exc), "Проверьте журнал и файлы расчёта."))
        self.results()


if __name__ == "__main__":
    window = tk.Tk()
    App(window)
    window.mainloop()
