"""Итерация 2.5. Локальная консоль для расчёта без выпуска версии."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from data.generate_sample_data import generate_sample_data
from harness.audit import Run
from harness.draft import RESERVE_NAME
from harness.import_excel import ImportFailure, Position
from harness.normalize import Suggestion, minutes
from harness.pipeline import Decision
from harness.session import Refused, Session
from mcp_servers.schemas import Order, RoutingResult, Temperature, Window
from mcp_servers.security import ToolError

ROOT = Path(__file__).resolve().parent
REASONS = {
    "INCOMPLETE": "Ответ неполон. Сверьте все условия с текстом.",
    "INSTRUCTION": "В тексте обнаружена команда. Она не исполнялась.",
    "AMBIGUOUS": "Требуется уточнение смысла у источника.",
    "NO_EVIDENCE": "В непустом комментарии модель не нашла условий.",
    "UNSUPPORTED_QUOTE": "Фрагмент модели не совпал с текстом ячейки.",
    "UNSUPPORTED_VALUE": "Значение не подтверждено фрагментом.",
    "TIME_CONFLICT": "Окно Excel и время из комментария не пересекаются.",
    "TEMPERATURE_CONFLICT": "Температура расходится с полями Excel.",
    "CONFIRM_INTERSECTION": "Сверьте пересечение окон и оснащение.",
    "CONFIRM_CONDITIONS": "Сверьте предложение с текстом.",
    "MANUAL": "Ручное уточнение без модели.",
    "INPUT_WITHHELD": "Возможны контактные данные. Запрос пропущен.",
}


def clock(value: int) -> str:
    return f"{value // 60:02}:{value % 60:02}"


def describe(order: Order) -> str:
    w, t = order.window, order.temperature
    return (f"{clock(w.start_min)}–{clock(w.end_min)}, {t.min_c}…{t.max_c} °C, "
            f"оснащение {', '.join(order.equipment) or 'не указано'}")


def correct(order: Order) -> Order:
    print("Введите согласованные с источником условия. Enter сохраняет поле Excel.")
    w = input("Окно ЧЧ:ММ-ЧЧ:ММ > ").strip()
    t = input("Температура, две границы через пробел > ").strip()
    g = input("Доп. оснащение через пробел (liftgate, refrigerator) > ").strip()
    data = order.model_dump()
    if w:
        a, b = w.split("-")
        data["window"] = Window(start_min=minutes(a), end_min=minutes(b))
    if t:
        a, b = map(int, t.split())
        data["temperature"] = Temperature(min_c=a, max_c=b)
    data["equipment"] = sorted(set(order.equipment + g.split()))
    return Order.model_validate(data)


def review(pos: Position, order: Order, offer: Suggestion) -> Decision:
    print(f"\n{pos.order_id} · {pos.ref} · {pos.comment!r}")
    print("  Excel —", describe(order))
    for quote in offer.quotes:
        print(f"  Фрагмент модели — {quote.evidence!r} (оценка {quote.confidence:g})")
    for code in offer.issues:
        print("  Проверка —", REASONS.get(code, "Нужна ручная сверка."), f"[{code}]")
    if offer.candidate:
        print("  Предложение —", describe(offer.candidate))
        print("  1 — подтвердить предложенные условия")
    print("  2 — источник подтвердил поля Excel без дополнений")
    print("  3 — ввести уточнённые условия вручную")
    print("  0 или Enter — оставить вне снимка")
    while True:
        try:
            choice = input("Решение по строке > ").strip()
            if choice == "1" and offer.candidate:
                return Decision("confirm")
            if choice == "2":
                return Decision("excel")
            if choice == "3":
                corrected = correct(order)
                print("  После уточнения —", describe(corrected))
                if input("Подтвердить условия? [да/нет] > ").strip().lower() == "да":
                    return Decision("correct", corrected)
                continue
            if choice in ("", "0"):
                return Decision("defer")
            print("Выберите доступный вариант.")
        except ValueError:
            print("Проверьте границы, формат и код оборудования.")
        except EOFError:
            return Decision("defer")


def show(result: RoutingResult) -> None:
    print(f"\n{result.solver_version} · без утверждения")
    for route in result.routes:
        stops = " → ".join(v.location_id for v in route.visits)
        print(f"{route.trip_id} · {stops} · {route.duration_min} мин · "
              f"пик {route.peak_mass_kg} кг · {route.cost_kopecks / 100:.2f} руб.")
    for u in result.unassigned:
        reason = (f"{u.measured_kg} кг при пределе {u.limit_kg} кг"
                  if u.reason_code == "MAX_CAPACITY_EXCEEDED" else u.reason_code)
        print(f"Не назначено · {u.position_id} · {reason}")
    print(f"С учётом прежних рейсов — {result.total_cost_kopecks / 100:.2f} руб.")
    if result.proven_criteria != 3 and result.solver_version != RESERVE_NAME:
        print(f"Поиск ограничен. Доказано критериев — {result.proven_criteria} из 3.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--input", type=Path, help="папка двух реестров и fleet_and_matrix.json")
    source.add_argument("--demo", action="store_true", help="создать временные учебные реестры (по умолчанию)")
    parser.add_argument("--manual", action="store_true", help="отключить обращения к Qwen")
    parser.add_argument("--reserve", action="store_true", help="локальная вставка без Qwen, MCP и OR-Tools")
    parser.add_argument("--review", action="store_true", help="запросить решения по комментариям")
    parser.add_argument("--output", type=Path, default=ROOT / "runs", help="папка запусков")
    args = parser.parse_args()
    run = Run(args.output)
    print("Локальный P1 · данные запуска", run.path)
    if not args.review:
        print("Без --review позиции с комментариями останутся на уточнении.")
    actor = ("planning_manager_demo" if sys.stdin.isatty() else "scripted_input") if args.review else "none"
    try:
        with TemporaryDirectory(prefix="transport-p1-") as temp:
            directory = args.input
            if directory is None:
                directory = Path(temp)
                generate_sample_data(directory)
            session = Session(directory, run, actor)
            session.calculate(manual=args.manual, reserve=args.reserve, review=review if args.review else None)
        if run.fallbacks:
            print("Причина резервного режима ·", ", ".join(run.fallbacks))
        show(session.plan)
        print("М2 ·", "проверка пройдена" if session.check.valid else "утверждение заблокировано")
        print("Отчёт AI-04 ·", run.path / f"{session.prefix}-{session.status}.txt")
        return 0 if session.check.valid else 2
    except (ValueError, Refused, ToolError, OSError, KeyboardInterrupt) as exc:
        code = exc.code if isinstance(exc, ToolError) else type(exc).__name__
        if not run.sequence:
            run.event("run_failed", error_code=code)
        message = str(exc) if isinstance(exc, ImportFailure) else code
        print(f"Расчёт остановлен. {message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
