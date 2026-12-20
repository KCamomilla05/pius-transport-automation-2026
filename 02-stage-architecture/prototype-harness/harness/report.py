"""М1. Чистый шаблон AI-04, UTF-8, целые копейки, метры, минуты и литры."""
from __future__ import annotations

from mcp_servers.schemas import RoutingResult, Snapshot
from .draft import RESERVE_NAME
from .validation import Check, incompatibilities

TEMPLATE = "AI-04/1.0"
STATES = {"pending": "Ожидает решения", "blocked": "Утверждение заблокировано",
          "approved": "Утверждена", "rejected": "Отклонена"}
KINDS = {"vehicle": "ТС", "driver": "Водитель", "carrier_trip": "Рейс ТК"}
SEARCH = {"none": "без прерывания", "deterministic": "достигнут лимит поиска",
          "wall_time": "достигнут лимит времени"}
REASONS = {"MASS": "Превышена грузоподъёмность", "VOLUME": "Недостаточен объём кузова",
           "VISITS": "Превышен лимит визитов", "EQUIPMENT": "Требуется оснащение",
           "TEMPERATURE": "Температурный режим", "WINDOW": "Окно обслуживания",
           "AVAILABILITY": "Доступность ресурса", "TRAVEL": "Недостаточно времени на дорогу",
           "OVERLAP": "Пересечение рейсов", "CARGO": "Группа груза", "PRECEDENCE": "Порядок операций",
           "LENGTH_MM": "Длина", "HEIGHT_MM": "Высота", "WIDTH_MM": "Ширина",
           "ITEM_MASS": "Масса места", "ITEM_VOLUME": "Объём места", "WAREHOUSE": "Склад"}


def clock(value: int) -> str:
    return f"{value//60:02d}:{value%60:02d}"


def rub(kopecks: int) -> str:
    whole, part = divmod(kopecks, 100)
    return f"{whole:,}".replace(",", " ") + f",{part:02d} руб."


def executor(r) -> str:
    return f"ТК {r.carrier_id}" if r.carrier_id else f"ТС {r.vehicle_id} · водитель {r.driver_id}"


def render(snapshot: Snapshot, plan: RoutingResult, check: Check, version: int,
           status: str, imported: dict, omitted: list[dict]) -> bytes:
    data = snapshot.payload
    orders = {o.position_id: o for o in data.orders}
    resources = {r.resource_id: r for r in data.resources}
    fixed = {t.trip_id: t for t in data.existing_trips}
    assigned = len(orders) - len(plan.unassigned)
    lines = [f"ПЛАН ПЕРЕВОЗОК   /   {data.planning_date}   /   v{version:02d}   /   {TEMPLATE}",
             f"Версия · {STATES[status]}   |   М2 · {'проверка пройдена' if check.valid else 'есть нарушения'}",
             f"Снимок {data.snapshot_id} / {data.snapshot_version}   |   Исходное предложение {plan.proposal_id}",
             f"SHA-256 снимка · {snapshot.sha256}",
             f"Правила {data.rules_version}   |   Матрица {data.matrix.version}   |   Тариф {data.tariff_version}",
             f"Источник версии · {plan.solver_version}",
             "", "01   ИТОГ ДНЯ",
             f"Импортировано {len(imported['positions'])}   |   В снимке {len(orders)}   |   Вне снимка {len(omitted)}",
             f"Сохранено рейсов {len(fixed)}   |   Новых {len(plan.routes)}   |   Отправок заданий 0"]
    if check.valid:
        lines += [f"Назначено позиций {assigned}   |   Без назначения в снимке {len(plan.unassigned)}",
                  f"Стоимость дня {rub(plan.total_cost_kopecks)}   |   Новый холостой пробег {plan.new_empty_m} м"]
    else:
        lines.append("Расчётные данные черновика не подтверждены. Выпуск запрещён.")
    if plan.solver_version == RESERVE_NAME:
        lines.append("Резервная вставка без оптимизатора. Оптимальность не проверялась.")
    elif plan.solver_version != "Ручная правка":
        lines.append(f"Доказано критериев {plan.proven_criteria} из 3   |   Поиск · {SEARCH[plan.search_limit]}")
    lines += ["", "02   КОНТРОЛЬ М2"]
    for c in check.counters:
        a, b = c["prior"], c["added"]
        lines.append(f"{KINDS[c['resource_type']]} {c['resource_id']}   {a} + {b} = {a+b} / {c['limit']} точек")
    if check.valid:
        lines.append("Проверены назначения, порядок и время операций, ресурсы, совместимость, загрузка и итоги.")
    for issue in check.issues:
        title = REASONS.get(issue.code, "Расхождение")
        subject = issue.subject
        for kind, name in KINDS.items():
            subject = subject.replace(kind + " · ", name + " · ")
        lines.append(f"[{issue.code}] {title} · {subject} · получено {issue.actual}, "
                     f"требуется {issue.expected} {issue.unit}".rstrip())
    lines += ["", "03   РЕЙСЫ И УЧАСТКИ"]
    for t in sorted([*data.existing_trips, *plan.routes], key=lambda trip: trip.trip_id):
        rec = check.trips.get(t.trip_id)
        if rec is None:
            lines.append(f"{t.trip_id} · нет проверенной привязки ресурса")
            continue
        old = t.trip_id in fixed
        r = t if old else resources[t.resource_id]
        lines += ["", f"{t.trip_id}   |   {executor(r)}   |   {'ранее назначен' if old else 'новый'}",
                  f"{clock(t.start_min)}–{clock(t.end_min)} · {t.end_min-t.start_min} мин · "
                  f"{rub(t.cost_kopecks)} · городских визитов {rec['city_visits']} · {rec['distance_m']} м"]
        if old:
            lines.append(f"Пик по М2 · {rec['peak_mass_kg']} кг · {rec['peak_volume_l']} л")
        else:
            lines.append(f"Пик по М2 · {rec['peak_mass_kg']} / {r.capacity_kg} кг · "
                         f"{rec['peak_volume_l']} / {r.capacity_l} л · кузов {r.temperature_c:+d} °C")
        for i, v in enumerate(t.visits, 1):
            ops = []
            for action, ids in (("выгрузка", v.delivery_position_ids), ("погрузка", v.pickup_position_ids)):
                if ids:
                    ops.append(action + " " + ", ".join(ids))
            lines.append(f"  {i:02d}  {clock(v.arrival_min)}–{clock(v.departure_min)}  {v.location_id} · " + " · ".join(ops))
        for s in rec["segments"]:
            lines.append(f"  {s['from_location_id']} → {s['to_location_id']}   {s['load_kg']} кг · "
                         f"{s['load_l']} л · {s['distance_m']} м · {s['duration_min']} мин")
        if not old and check.valid:
            ids = sorted(k for v in t.visits for k in v.pickup_position_ids)
            alternatives = [x for x in resources.values() if x.kind != r.kind]
            if not alternatives:
                lines.append("Альтернативный исполнитель для этих позиций не рассчитывался.")
            for alt in sorted(alternatives, key=lambda x: x.resource_id):
                prefix = f"  Альтернатива · {executor(alt)} · "
                problem = next(((k, row) for k in ids for row in incompatibilities(orders[k], alt)), None)
                if problem:
                    k, (code, fact, needed, unit) = problem
                    if code == "EQUIPMENT":
                        gear = {"liftgate": "гидроборт", "refrigerator": "рефрижератор"}
                        lines.append(prefix + f"{k} [{code}] отсутствует {gear[needed]}.")
                    else:
                        lines.append(prefix + f"{k} [{code}] {REASONS[code]} · {fact}, требуется {needed} {unit}".rstrip())
                else:
                    lines.append(prefix + "отдельный расчёт тех же позиций не выполнялся.")
    lines += ["", "04   БЕЗ НАЗНАЧЕНИЯ И ЗАМЕЧАНИЯ ИМПОРТА"]
    for u in sorted(plan.unassigned, key=lambda x: x.position_id):
        if not check.valid:
            lines.append(f"{u.position_id} · причина требует проверки")
            continue
        if u.reason_code == "MAX_CAPACITY_EXCEEDED":
            text = f"{u.measured_kg} кг при пределе {u.limit_kg} кг"
        elif u.reason_code == "NO_COMPATIBLE_RESOURCE":
            text = "совместимых и доступных профилей 0 из " + str(len(resources))
        else:
            text = "не включена в текущую версию, невозможность перевозки не доказана"
        lines.append(f"{u.position_id} [{u.reason_code}] · {text}")
    for x in omitted:
        lines.append(f"{x['position']} [{x['code']}] · {x['ref']} · {x['details']}")
    for err in imported["issues"]:
        lines.append(f"{err['file']}/{err['sheet']} · строка {err['row']} [{err['code']}] · {err['message']}")
    if not (plan.unassigned or omitted or imported["issues"]):
        lines.append("Нет.")
    return ("\n".join(lines) + "\n").encode("utf-8")
