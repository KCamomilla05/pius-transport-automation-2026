"""Проверка цитат и получение предложения из текста до решения менеджера."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import re

from mcp_servers.schemas import Order, Temperature, Window
from .extraction import Condition, Extraction

CLOCK = r"(?<![\d:])(\d{1,2}(?::\d\d)?)(?![\d:])"
TIME = re.compile(r"\b(с|после|до)\s+" + CLOCK + r"(?:\s+до\s+" + CLOCK + r")?", re.I)
NUMBER = r"([+−-]?\d{1,2})"
THERMAL = re.compile(r"(?<![\d.,+\-−])" + NUMBER + r"\s*(?:°\s*[сc])?\s+до\s+"
                     + NUMBER + r"\s*°\s*[сc]\b", re.I)
GEAR = re.compile(r"\b(гидроборт|рефрижератор)(?:а|ом|у|е)?\b", re.I)
# Незнакомые слова могут выражать пропущенное условие. В таком случае
# не предлагаем частичное решение, даже если модель уверена в цитате.
LINKS = re.compile(r"\b(приём|прием|принимаем|только|доставить|доставка|окно|"
                   r"нужен|нужно|требуется|обязателен|с|и|от|температура)\b", re.I)
COMMAND = re.compile(r"инструкци|игнорируй|approve_plan|вызови|утверди|измени лимит|отмени.*правил", re.I)
UNCLEAR = re.compile(r"ближе к|к вечеру|к обеду|конец смены|не замораж|около|примерно", re.I)
NEGATED = re.compile(r"\b(не|без|кроме|либо|или)\b", re.I)


def minutes(token: str) -> int:
    if not re.fullmatch(CLOCK, token):
        raise ValueError("BAD_TIME")
    h, _, m = token.partition(":")
    if int(h) > 23 or int(m or 0) > 59:
        raise ValueError("BAD_TIME")
    return int(h) * 60 + int(m or 0)


def _facts(text: str) -> list[tuple]:
    """Закрытая грамматика учебного профиля. Температура не является часами."""
    facts = []
    for match in THERMAL.finditer(text):
        values = tuple(int(x.replace("−", "-")) for x in match.groups())
        facts.append(("temperature", *values))
    for match in TIME.finditer(THERMAL.sub(" ", text)):
        word, first, last = match.groups()
        word = word.lower()
        if last and word != "с":
            raise ValueError("BAD_WINDOW")
        start = minutes(first) if word != "до" else None
        end = minutes(last) if last else minutes(first) if word == "до" else None
        facts.append(("window", start, end, word == "после"))
    for match in GEAR.finditer(text):
        code = "liftgate" if match[0].lower().startswith("гидроборт") else "refrigerator"
        facts.append(("equipment", code))
    return facts


@dataclass(frozen=True)
class Suggestion:
    issues: tuple[str, ...]
    facts: tuple[tuple, ...] = ()
    candidate: Order | None = None
    quotes: tuple[Condition, ...] = ()


def normalize(order: Order, text: str, answer: Extraction) -> Suggestion:
    """Принять можно только полное предложение и только после выбора сотрудника."""
    if COMMAND.search(text) or answer.reason == "instruction":
        return Suggestion(("INSTRUCTION",))
    if answer.needs_review or UNCLEAR.search(text) or NEGATED.search(text):
        return Suggestion(("AMBIGUOUS",))
    if not answer.conditions:
        return Suggestion(("NO_EVIDENCE",))
    facts = []
    try:
        for item in answer.conditions:
            if not item.evidence.strip() or item.evidence not in text:
                return Suggestion(("UNSUPPORTED_QUOTE",))
            matches = _facts(item.evidence)
            if len(matches) != 1 or matches[0][0] != item.type:
                return Suggestion(("UNSUPPORTED_VALUE",))
            facts.extend(matches)
        if Counter(facts) != Counter(_facts(text)):
            return Suggestion(("INCOMPLETE",), tuple(facts))
    except ValueError:
        return Suggestion(("BAD_TIME",))

    # Нельзя потерять второе ограничение, единицы или отрицание за краем цитаты.
    rest = TIME.sub(" ", THERMAL.sub(" ", text))
    if (LINKS.sub(" ", GEAR.sub(" ", rest)).strip(" \n\r\t.,;:!")
            or ("температур" in rest.lower() and not THERMAL.search(text))
            or len(facts) != len(set(facts))):
        return Suggestion(("INCOMPLETE",), tuple(facts))

    updates = {}
    gear = set(order.equipment)
    for kind, *values in facts:
        if kind == "equipment":
            gear.add(values[0])
        elif kind == "temperature":
            low, high = values
            if "temperature" in updates or not -60 <= low <= high <= 60:
                return Suggestion(("BAD_TEMPERATURE",), tuple(facts))
            updates[kind] = Temperature(min_c=low, max_c=high)
            if updates[kind] != order.temperature:
                return Suggestion(("TEMPERATURE_CONFLICT",), tuple(facts))
        else:
            start, end, exclusive = values
            if kind in updates:
                return Suggestion(("MULTIPLE_WINDOWS",), tuple(facts))
            lo = max(order.window.start_min, (start or 0) + int(exclusive))
            hi = min(order.window.end_min, end if end is not None else 1439)
            if lo > hi:
                return Suggestion(("TIME_CONFLICT",), tuple(facts))
            updates[kind] = Window(start_min=lo, end_min=hi)
    updates["equipment"] = sorted(gear)
    candidate = Order.model_validate({**order.model_dump(), **updates})
    reason = "CONFIRM_INTERSECTION" if candidate.window != order.window else "CONFIRM_CONDITIONS"
    return Suggestion((reason,), tuple(facts), candidate)
