"""Серия AI-02/1.3 на фиксированных примерах. Только извлечение и проверка комментариев."""
from __future__ import annotations

import hashlib
import http.client
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from harness import extraction, pipeline
from harness.audit import Run
from harness.import_excel import Registry
from mcp_servers.geocode_server import GeocodeCatalog
from mcp_servers.schemas import FleetFixture

DATA = ROOT.parent / "experiments" / "2.6"
INPUT = DATA / "input"
DRAFT = DATA / "reference" / "ai02-draft.json"
BATCH = 10


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def save(path: Path, data: dict) -> None:
    with path.open("x", encoding="utf-8", newline="\n") as out:
        json.dump(data, out, ensure_ascii=False, indent=2, allow_nan=False)
        out.write("\n")


def inputs():
    """Проверить источники до первого запроса. Эталон не передаётся адаптеру."""
    draft = json.loads(DRAFT.read_bytes())
    for name in ("supply_orders.xlsx", "sales_orders.xlsx", "fleet_and_matrix.json"):
        if sha(INPUT / name) != draft["inputs"][name]:
            raise ValueError(f"Изменён входной файл {name}")
    fleet = FleetFixture.model_validate_json((INPUT / "fleet_and_matrix.json").read_bytes())
    catalog = GeocodeCatalog(fleet.geocodes)
    registry = Registry(fleet.planning_date, {r.warehouse_id for r in fleet.resources})
    for source in ("supply", "sales"):
        registry.load(INPUT / f"{source}_orders.xlsx")
    registry.check_size()
    if registry.issues or len(registry.positions) != len(draft["cases"]) or len(draft["cases"]) != 100:
        raise ValueError("Ожидалось 100 позиций без замечаний")
    orders = {}
    for case, (key, pos) in zip(draft["cases"], registry.positions.items(), strict=True):
        if (case["order"], case["source"], case["cell"], case["comment"]) != (
                pos.order_id, pos.source, f"U{pos.excel_row}", pos.comment):
            raise ValueError(f"Расхождение с реестром в {pos.ref}")
        address = catalog.lookup(pos.destination)
        if address.status != "unique" or address.candidates[0].location_id not in fleet.matrix.node_ids:
            raise ValueError(f"Неоднозначный адрес в {pos.ref}")
        orders[key] = pos.to_order(address.candidates[0].location_id)
        extraction.request_body("T01", pos.comment)
    return draft, registry, orders


def local_info(endpoint: str) -> dict:
    client = http.client.HTTPConnection("127.0.0.1", 11434, timeout=10)
    try:
        client.request("GET", "/api/" + endpoint)
        response = client.getresponse()
        if response.status != 200:
            raise RuntimeError("Не получены сведения о локальной модели")
        return json.loads(response.read(1048576))
    finally:
        client.close()


def run_series() -> Path:
    draft, registry, orders = inputs()
    model = next(m for m in local_info("tags")["models"] if m["name"] == extraction.MODEL)
    directory = ROOT / "runs" / ("ai02-" + uuid4().hex)
    directory.mkdir(parents=True)
    metadata = dict(started=now(), model=model["name"], digest=model["digest"],
                    ollama=local_info("version")["version"], quantization=model["details"]["quantization_level"],
                    options=extraction.request_body("T01", "Проверка")["options"],
                    contract=extraction.CONTRACT, reference_sha256=sha(DRAFT), inputs=draft["inputs"],
                    batch_size=BATCH, batch_limit_s=pipeline.LLM_BUDGET, request_limit_s=pipeline.LLM_TIMEOUT,
                    source_sha256={f: sha(ROOT / f) for f in (
                        "harness/ai-02.txt", "harness/extraction.py", "harness/normalize.py",
                        "harness/pipeline.py", "../mcp-servers/ai-02-extraction.schema.json")})
    save(directory / "series.json", metadata)
    print("Серия", directory.name, flush=True)
    start = time.perf_counter()
    keys = list(orders)
    results = []
    for offset in range(0, len(keys), BATCH):
        batch = {key: orders[key] for key in keys[offset:offset + BATCH]}
        run = Run(directory)
        run.actor = "ai02_experiment"
        run.event("run_started", contract=extraction.CONTRACT, mode="extraction_only", offset=offset)
        pipeline._extract(run, batch, registry, manual=False)
        records = json.loads((run.path / "extraction.json").read_bytes())
        run.event("batch_finished", rows=len(records), responses=sum("raw_answer" in v for v in records.values()))
        results.append(dict(run_id=run.id, offset=offset, records=records))
        print("Проверено", offset + len(batch), "из", len(keys), flush=True)
    save(directory / "results.json", dict(series=directory.name, metadata=metadata, finished=now(),
         elapsed_ms=round((time.perf_counter()-start)*1000), batches=results))
    return directory


if __name__ == "__main__":
    if sys.argv[1:] != ["--run"]:
        raise SystemExit("Для запуска локальной Qwen укажите --run")
    print(run_series() / "results.json")
