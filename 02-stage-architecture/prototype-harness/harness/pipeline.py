"""P1. Импорт → проверка адресов → извлечение → уточнение → MCP → предложение."""
from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from time import monotonic
from typing import Callable

from pydantic import ValidationError

from mcp_servers.schemas import FleetFixture, Order, RoutingResult, SnapshotPayload, canonical_json
from mcp_servers.security import ToolError
from mcp_servers.geocode_server import GeocodeCatalog
from mcp_servers.snapshot_server import make_snapshot
from . import extraction
from .audit import Run
from .draft import insert_locally
from .import_excel import ImportFailure, Position, Registry
from .mcp_client import Channel
from .normalize import Suggestion, normalize

LLM_TIMEOUT = 60
LLM_BUDGET = 180
OUTAGES = {"MCP_UNAVAILABLE", "MCP_DISCONNECTED", "MCP_TIMEOUT",
           "SOLVER_TIMEOUT", "SOLVER_BUSY", "SOLVER_FAILED"}


@dataclass(frozen=True)
class Decision:
    action: str
    order: Order | None = None


Reviewer = Callable[[Position, Order, Suggestion], Decision]


def _fields(order: Order) -> dict:
    return order.model_dump(include={"window", "temperature", "equipment"})


def _decide(initial: Order, offer: Suggestion, decision: Decision) -> Order | None:
    if decision.action == "defer":
        return None
    if decision.action == "excel":
        return initial
    if decision.action == "confirm" and offer.candidate:
        return offer.candidate
    if decision.action == "correct" and decision.order:
        # Ручная корректировка разрешена только для полей извлечения.
        return Order.model_validate({**initial.model_dump(), **_fields(decision.order)})
    raise ToolError("INVALID_REVIEW")


def _import(directory: Path, run: Run) -> tuple[FleetFixture, Registry]:
    with (directory / "fleet_and_matrix.json").open("rb") as src:
        raw = src.read(2_000_001)
    if len(raw) > 2_000_000:
        raise ImportFailure("Превышен размер справочника")
    try:
        fleet = FleetFixture.model_validate_json(raw)
    except ValidationError as exc:
        raise ImportFailure("Проверьте структуру fleet_and_matrix.json") from exc
    if fleet.scope != "P1":
        raise ImportFailure("Недопустимая область данных")
    registry = Registry(fleet.planning_date, {r.warehouse_id for r in fleet.resources})
    for source in ("supply", "sales"):
        registry.load(directory / f"{source}_orders.xlsx")
    # Оригинал учебной ячейки хранится отдельно от ответа и решения.
    # При признаках контактных данных оставляем только ссылку на исходный файл.
    info = {"day": fleet.planning_date, "positions": {k: p.ref for k, p in registry.positions.items()},
            "comments": {k: p.comment for k, p in registry.positions.items()
                         if p.comment and not extraction.CONTACT.search(p.comment)},
            "issues": registry.issues}
    run.save("import.json", info)
    print(f"Импортировано {len(registry.positions)} позиций. Замечаний — {len(registry.issues)}.")
    for e in registry.issues:
        print(f"  {e['file']} / {e['sheet']} / строка {e['row']}. {e['message']}")
    registry.check_size()
    if not registry.positions:
        raise ImportFailure("Нет корректных позиций")
    run.event("import_result", positions=len(registry.positions), issues=len(registry.issues))
    return fleet, registry


def _addresses(run: Run, fleet: FleetFixture, registry: Registry, omitted: list[dict],
               reserve: bool) -> tuple[dict[str, Order], bool]:
    orders = {}
    if not reserve:
        try:
            with Channel(run, catalog=fleet.geocodes) as channel:
                results = {k: channel.locate(p.destination) for k, p in registry.positions.items()}
        except ToolError as exc:
            if exc.code not in OUTAGES:
                raise
            run.event("fallback_entered", code=exc.code, stage="address")
            reserve = True
    if reserve:
        catalog = GeocodeCatalog(fleet.geocodes)
        results = {k: catalog.lookup(p.destination) for k, p in registry.positions.items()}
        run.event("local_addresses", positions=len(results))
    for key, pos in registry.positions.items():
        result = results[key]
        if result.status == "unique":
            node = result.candidates[0].location_id
            if node in fleet.matrix.node_ids and node != pos.warehouse_id:
                orders[key] = pos.to_order(node)
            else:
                result_code = "invalid_node"
        else:
            result_code = result.status
        if key not in orders:
            ref = f"{pos.source}_orders.xlsx/Orders/D{pos.excel_row}"
            omitted.append(dict(position=key, ref=ref, code="ADDRESS_" + result_code.upper(),
                                details=f"вариантов адреса — {len(result.candidates)}"))
            run.event("address_review", position=key, ref=ref, code=result_code)
            print(f"  {pos.order_id} · {ref} · уточнить адрес ({result_code})")
    print(f"Однозначных адресов — {len(orders)} из {len(registry.positions)}.")
    return orders, reserve


def _extract(run: Run, orders: dict[str, Order], registry: Registry,
             manual: bool) -> dict[str, Suggestion]:
    mode = "MANUAL" if manual else None
    elapsed = 0.0
    offers = {}
    records = {}
    number = 0
    for key, order in orders.items():
        pos = registry.positions[key]
        text = pos.comment
        record = {"ref": pos.ref, "contract": extraction.CONTRACT}
        usage = {}
        if not text.strip():
            offer = Suggestion(("SKIPPED_EMPTY",))
        elif mode:
            offer = Suggestion((mode,))
        elif extraction.CONTACT.search(text):
            offer = Suggestion(("INPUT_WITHHELD",))
        elif elapsed >= LLM_BUDGET:
            mode = "BUDGET_EXHAUSTED"
            run.event("fallback_entered", code=mode)
            offer = Suggestion((mode,))
        else:
            number += 1
            item_id = f"T{number:02d}"
            print(f"  Qwen · {pos.order_id} · {pos.ref}", flush=True)
            run.event("extraction_started", position=key, item_id=item_id, model=extraction.MODEL)
            start = monotonic()
            timeout = min(LLM_TIMEOUT, LLM_BUDGET - elapsed)
            try:
                content, usage = extraction.ask(item_id, text, timeout)
                record.update(item_id=item_id, raw_answer=content)
                if monotonic() - start > timeout:
                    raise extraction.ModelError("OLLAMA_TIMEOUT")
                answer = extraction.parse_answer(content)
                offer = replace(normalize(order, text, answer), quotes=tuple(answer.conditions))
            except extraction.ModelError as exc:
                code = str(exc)
                if code in ("OLLAMA_UNAVAILABLE", "OLLAMA_TIMEOUT"):
                    mode = code
                    run.event("fallback_entered", code=code)
                    print("  Модель недоступна. Оставшиеся комментарии требуют ручной проверки.")
                offer = Suggestion((code,))
            duration = monotonic() - start
            elapsed += duration
            usage.update(duration_ms=round(duration * 1000))
            print(f"    {duration:.2f} с · {', '.join(offer.issues)}")
        records[key] = {**record, **usage, "codes": offer.issues, "facts": offer.facts,
                        "suggested": _fields(offer.candidate) if offer.candidate else None}
        run.event("extraction_result", position=key, ref=pos.ref, codes=offer.issues, **usage)
        offers[key] = offer
    run.save("extraction.json", records)
    return offers


def _review(run: Run, registry: Registry, orders: dict[str, Order],
            offers: dict[str, Suggestion], review: Reviewer | None, actor: str) -> list[Order]:
    accepted = []
    decisions = {}
    for key, order in orders.items():
        pos = registry.positions[key]
        if not pos.comment.strip():
            accepted.append(order)
            continue
        suggestion = offers[key]
        decision = review(pos, order, suggestion) if review else Decision("defer")
        final = _decide(order, suggestion, decision)
        if final is not None:
            accepted.append(final)
        decisions[key] = dict(action=decision.action, actor=actor, original=_fields(order),
                              confirmed=_fields(final) if final else None)
        run.event("condition_review", position=key, actor=actor, action=decision.action,
                  status="confirmed" if final else "pending", result_ref="decisions.json")
    run.save("decisions.json", decisions)
    return accepted


def execute(directory: Path, run: Run, *, manual: bool = False, review: Reviewer | None = None,
            actor: str = "none", reserve: bool = False) -> RoutingResult:
    """Оперативный сеанс. У каждого нового запуска собственная неизменяемая копия данных."""
    run.actor = actor
    run.event("run_started", mode="reserve" if reserve else "manual" if manual else "hybrid",
              contract=extraction.CONTRACT)
    try:
        fleet, registry = _import(directory, run)
    except (OSError, ValueError) as exc:
        run.event("import_result", error_code=type(exc).__name__)
        raise
    omitted = []
    if reserve:
        run.event("fallback_entered", code="LOCAL_REQUEST", stage="address")
    orders, reserve = _addresses(run, fleet, registry, omitted, reserve)
    offers = _extract(run, orders, registry, manual or reserve)
    accepted = _review(run, registry, orders, offers, review, actor)
    confirmed = {o.position_id for o in accepted}
    for key in orders.keys() - confirmed:
        omitted.append(dict(position=key, ref=registry.positions[key].ref, code="REVIEW_REQUIRED",
                            details="условия не подтверждены · " + ", ".join(offers[key].issues)))
    run.save("exclusions.json", sorted(omitted, key=lambda x: x["position"]))
    print(f"К расчёту — {len(accepted)}. Требуют уточнения — {len(registry.positions)-len(accepted)}.")
    if not accepted:
        raise ImportFailure("После проверки нет доступных позиций")
    reserved = {k for t in fleet.existing_trips for k in t.position_ids}
    if reserved - {o.position_id for o in accepted}:
        raise ImportFailure("Не подтверждены все позиции ранее назначенных рейсов")
    payload = SnapshotPayload(
        snapshot_id="S-" + run.id[4:], snapshot_version=1, scope=fleet.scope,
        planning_date=fleet.planning_date, tariff_version=fleet.tariff_version,
        orders=accepted, resources=fleet.resources, existing_trips=fleet.existing_trips,
        matrix=fleet.matrix,
    )
    snapshot = make_snapshot(payload)
    run.save("planning_snapshot.json", snapshot)
    run.event("snapshot_created", snapshot_id=payload.snapshot_id, snapshot_version=1,
              snapshot_sha256=snapshot.sha256, accepted=len(accepted))
    if not reserve:
        try:
            with Channel(run, snapshot=snapshot) as channel:
                result = channel.solve()
        except ToolError as exc:
            if exc.code not in OUTAGES:
                raise
            run.event("fallback_entered", stage="routing", code=exc.code, snapshot_id=payload.snapshot_id)
            reserve = True
    if reserve:
        result, trials, limited = insert_locally(snapshot)
        run.event("local_insertion", snapshot_id=payload.snapshot_id, trials=trials, limited=limited,
                  unassigned=len(result.unassigned))
    run.save("proposal.json", result)
    run.event("proposal_received", proposal_id=result.proposal_id, snapshot_id=result.snapshot_id,
              status="unverified", source="local" if reserve else "routing_solve", human_gate_status="pending")
    return result
