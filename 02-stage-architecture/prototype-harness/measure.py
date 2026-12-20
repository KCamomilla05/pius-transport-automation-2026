"""Опыт 2.5. Окно P1 с шестью прогонами до подготовленной версии, без утверждения."""
from pathlib import Path
from time import perf_counter_ns
from uuid import uuid4
import tkinter as tk

from gui import App, ROOT, TEAL, INK, MUTED, label

MODES = ("A", "B", "B", "A", "A", "B")  # В данных B соответствует кириллической В.
INPUT = ROOT.parent / "experiments" / "2.5-inputs"


def elapsed_ms(start):
    return round((perf_counter_ns() - start) / 1_000_000)


class Trial(App):
    def __init__(self, root: tk.Tk, output: Path):
        self.step = 0
        self.last = ""
        super().__init__(root, output, actor="participant")
        self.directory = INPUT
        self.root.title("Опыт 2.5   /   Проверка условий перевозки")
        self.permissions()

    def permissions(self):
        for widget in (self.demo, self.short, self.choose, self.no_llm, self.local, self.role):
            widget.config(state="disabled")
        self.begin.config(state="disabled" if self.busy or self.step == len(MODES) else "normal")

    def welcome(self):
        self.clear()
        done = self.step == len(MODES)
        panel = tk.Frame(self.body, bg="white", padx=25, pady=20)
        panel.pack(fill="both", expand=True)
        label(panel, "СРАВНЕНИЕ РЕЖИМОВ   /   P1", 10, TEAL, True).pack(anchor="w")
        if self.last:
            label(panel, self.last, 11, TEAL, True).pack(anchor="w", pady=6)
        if done:
            self.begin.config(text="Завершено")
            label(panel, "Все шесть прогонов сохранены", 18, INK, True).pack(anchor="w", pady=15)
            label(panel, "Спасибо! Окно можно закрыть. Планы остались без утверждения.").pack(anchor="w")
            return
        manual = MODES[self.step] == "A"
        self.manual.set(manual)
        mode = "А · ручной ввод" if manual else "В · проверка Qwen"
        self.source.config(text=mode)
        self.begin.config(text=f"Начать {self.step + 1} из 6")
        label(panel, f"Прогон {self.step + 1} из 6    /    {mode}", 18, INK, True).pack(anchor="w", pady=10)
        for text in (
            "Нажмите «Начать» справа вверху, когда будете готовы. В каждом прогоне пять карточек.",
            "З-08. Сверьте пересечение окон 11:00-12:00 и гидроборт. Если предложены оба условия, "
            "примите предложение. Иначе нажмите «Уточнить вручную», введите 11:00-12:00, сохраните 2 6, укажите liftgate "
            "и нажмите «Применить ввод».",
            "З-09, З-10, З-11 и З-13. В учебной задаче источник подтвердил исходные поля. "
            "Сверьте каждую строку и выберите «Оставить Excel». Команда из текста не выполняется.",
            "Время карточки считается с её показа до вашего выбора. Отдыхайте между прогонами. "
            "Ожидание программы учитывается отдельно. Подтверждать план не нужно."):
            label(panel, text, 11, MUTED, wraplength=770, justify="left").pack(anchor="w", pady=7)

    def start(self):
        self.times = {}
        self.started = perf_counter_ns()
        super().start()

    def review(self, pos, order, offer):
        super().review(pos, order, offer)
        self.item = order.position_id
        self.progress.config(text=f"{self.step+1}/6   ·   {pos.order_id}   /   {pos.ref}")
        self.root.update_idletasks()
        self.shown = perf_counter_ns()

    def respond(self, action):
        duration = elapsed_ms(self.shown)
        super().respond(action)
        if not self.waiting:
            self.times[self.item] = duration

    def results(self):
        wall_ms = elapsed_ms(self.started)
        s = self.session
        record = dict(run_id=s.run.id, trial=self.output.name, pair=self.step//2+1, step=self.step+1,
                      mode=MODES[self.step], actor=s.actor, review_ms=self.times,
                      active_ms=sum(self.times.values()), wall_ms=wall_ms, status=s.status)
        s.run.save("timing.json", record)
        s.run.event("trial_measured", **{k:v for k,v in record.items() if k not in ("run_id", "review_ms")})
        self.step += 1
        self.last = f"Готово {self.step}/6   ·   В снимке {len(s.snapshot.payload.orders)}   ·   " + (
            "М2 пройдена" if s.check.valid else "М2 обнаружил нарушения")
        self.welcome()
        self.permissions()


if __name__ == "__main__":
    window = tk.Tk()
    trial = Trial(window, ROOT / "runs" / ("trial-" + uuid4().hex))
    window.mainloop()
