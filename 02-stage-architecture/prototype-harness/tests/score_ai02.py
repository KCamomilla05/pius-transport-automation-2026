"""Пересчёт опыта 2.6.2 из сохранённых ответов. Модель и решатель не вызываются."""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
from statistics import median

from ai02_series import DRAFT, ROOT, extraction, inputs, pipeline, save, sha
from harness import normalize as rules


def expected(case: dict) -> list[tuple]:
    facts = []
    for condition in case["expected"]["conditions"]:
        key, value = condition["type"], condition["value"]
        if key == "window":
            facts.append((key, value["start_min"], value["end_min"], value["start_exclusive"]))
        elif key == "temperature":
            facts.append((key, value["min_c"], value["max_c"]))
        elif key == "equipment":
            facts.append((key, value))
        else:
            raise ValueError(f"Неизвестный тип {key}")
    return facts


def direct_rules(text: str) -> tuple[list[tuple], str | None]:
    """Детерминированное сравнение с тем же словарём, без обращения к модели."""
    if rules.COMMAND.search(text):
        return [], "instruction"
    if rules.UNCLEAR.search(text) or rules.NEGATED.search(text):
        return [], "ambiguous"
    return rules._facts(text), None


def comparison(case: dict, facts, reason, valid: bool = True) -> dict:
    want, got = Counter(expected(case)), Counter(map(tuple, facts))
    missing, extra = list((want-got).elements()), list((got-want).elements())
    mark = case["expected"]
    reason_ok = valid and reason == mark["reason"] and (reason is not None) == mark["needs_review"]
    return dict(tp=sum((want & got).values()), fp=len(extra), fn=len(missing), missing=missing,
                extra=extra, reason_ok=reason_ok, exact=reason_ok and not (missing or extra))


def projected(case: dict, original: dict) -> dict | None:
    """Независимо проверить, что предложение реализует согласуемые условия из разметки."""
    if case["expected"]["needs_review"] or case["negation"] or case["conflict_with_excel"]:
        return None
    window = original["window"].copy()
    gear = set(original["equipment"])
    for kind, *args in expected(case):
        if kind == "window":
            lo, hi, exclusive = args
            if lo is not None:
                window["start_min"] = max(window["start_min"], lo+int(exclusive))
            if hi is not None:
                window["end_min"] = min(window["end_min"], hi)
            if window["start_min"] > window["end_min"]:
                raise ValueError(f"Непомеченный конфликт времени {case['order']}")
        elif kind == "equipment":
            gear.add(args[0])
        elif dict(min_c=args[0], max_c=args[1]) != original["temperature"]:
            raise ValueError(f"Непомеченный конфликт температуры {case['order']}")
    return dict(window=window, equipment=sorted(gear), temperature=original["temperature"])


def metrics(rows: list[dict], method: str) -> dict:
    totals = {k:sum(r[method][k] for r in rows) for k in ("tp", "fp", "fn", "exact", "reason_ok")}
    tp, fp, fn = totals["tp"], totals["fp"], totals["fn"]
    return dict(**totals, n=len(rows), precision=tp/(tp+fp) if tp+fp else None,
                recall=tp/(tp+fn) if tp+fn else None, f1=2*tp/(2*tp+fp+fn) if 2*tp+fp+fn else None)


def evaluate(data: dict) -> dict:
    draft, registry, orders = inputs()
    meta = data["metadata"]
    if sha(DRAFT) != meta["reference_sha256"] or draft["inputs"] != meta["inputs"]:
        raise ValueError("Разметка или исходные данные изменены")
    if any(sha(ROOT / f) != h for f, h in meta["source_sha256"].items()):
        raise ValueError("Изменились правила обработки серии")
    records = {}
    for batch in data["batches"]:
        if batch["offset"] != len(records) or len(batch["records"]) != meta["batch_size"]:
            raise ValueError("Нарушена последовательность партий")
        for key, record in batch["records"].items():
            if key in records:
                raise ValueError("Повтор измерения")
            records[key] = (batch["run_id"], record)
    if set(records) != set(orders):
        raise ValueError("Неполный набор измерений")
    rows = []
    for case, (key, order) in zip(draft["cases"], orders.items(), strict=True):
        pos = registry.positions[key]
        run_id, record = records[key]
        if record["ref"] != pos.ref or record["contract"] != meta["contract"]:
            raise ValueError(f"Источник изменён {key}")
        original = pipeline._fields(order)
        answer = None
        if "raw_answer" in record:
            try:
                answer = extraction.parse_answer(record["raw_answer"])
            except extraction.ModelError:
                if record["codes"] != ["INVALID_ANSWER"]:
                    raise
        if answer:
            replay = rules.normalize(order, pos.comment, answer)
            proposal = pipeline._fields(replay.candidate) if replay.candidate else None
            if (list(replay.issues) != record["codes"] or list(map(list, replay.facts)) != record["facts"]
                    or proposal != record["suggested"]):
                raise ValueError(f"Не воспроизведён результат {key}")
        baseline, reason = direct_rules(pos.comment)
        score = comparison(case, record["facts"], answer.reason if answer else None, answer is not None)
        candidate = record["suggested"]
        valid_offer = candidate is not None and candidate == projected(case, original)
        rows.append(dict(order=case["order"], source=pos.source, key=key, ref=pos.ref,
                         run_id=run_id, original=original,
                         expected=expected(case), hybrid=score, direct=comparison(case, baseline, reason),
                         direct_facts=baseline, direct_reason=reason, valid_answer=answer is not None,
                         code=record["codes"][0], duration_ms=record.get("duration_ms"),
                         offered=candidate is not None, incorrect_offer=candidate is not None and not valid_offer,
                         changed=candidate is not None and candidate != original))
    duration = [r["duration_ms"] for r in rows if r["duration_ms"] is not None]
    stats = {}
    for source in ("supply", "sales", "all"):
        group = [r for r in rows if source == "all" or r["source"] == source]
        stats[source] = {method:metrics(group, method) for method in ("hybrid","direct")}
        stats[source].update({name:sum(r[name] for r in group) for name in
                              ("valid_answer","offered","incorrect_offer","changed")})
    return dict(stats=stats, codes=Counter(r["code"] for r in rows), requests=len(duration),
                llm_ms=sum(duration), median_ms=median(duration) if duration else None, rows=rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    parser.add_argument("--save", type=Path, help="Сохранить новый файл без перезаписи")
    args = parser.parse_args()
    output = evaluate(json.loads(args.results.read_bytes()))
    if args.save:
        save(args.save, output)
    print(json.dumps({k:v for k,v in output.items() if k != "rows"}, indent=2, ensure_ascii=False))
