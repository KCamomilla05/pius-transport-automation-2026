"""Локальное извлечение AI-02/1.3 без инструментов и истории сообщений."""
from __future__ import annotations

import http.client
import json
import re
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, ValidationError, model_validator

from mcp_servers.schemas import StrictModel
from mcp_servers.stdio_server import decode_json

CONTRACT = "AI-02/1.3"
MODEL = "qwen2.5:3b"
SCHEMA = json.loads((Path(__file__).resolve().parents[2] /
                     "mcp-servers/ai-02-extraction.schema.json").read_text(encoding="utf8"))
SYSTEM = Path(__file__).with_name("ai-02.txt").read_text(encoding="utf8").rstrip()
# В учебном профиле обрабатываются только обезличенные комментарии.
CONTACT = re.compile(r"@|https?://|(?:\d[\s().-]*){7,}|телефон|паспорт|контакт", re.I)


class Condition(StrictModel):
    type: Literal["window", "temperature", "equipment"]
    evidence: Annotated[str, Field(min_length=1, max_length=500)]
    confidence: Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]


class Extraction(StrictModel):
    conditions: Annotated[list[Condition], Field(max_length=6)]
    needs_review: bool
    reason: Literal["ambiguous", "instruction"] | None

    @model_validator(mode="after")
    def consistent(self):
        if self.needs_review != (self.reason is not None) or (self.needs_review and self.conditions):
            raise ValueError("inconsistent review flags")
        return self


class ModelError(Exception):
    pass


def parse_answer(content: str) -> Extraction:
    try:
        return Extraction.model_validate(decode_json(content.encode("utf-8")))
    except (ValidationError, ValueError, RecursionError) as exc:
        raise ModelError("INVALID_ANSWER") from exc


def request_body(item_id: str, text: str) -> dict:
    if not text.strip() or len(text) > 500 or CONTACT.search(text):
        raise ModelError("INPUT_WITHHELD")
    user = json.dumps({"id": item_id, "comment": text}, ensure_ascii=False, separators=(",", ":"))
    return {"model": MODEL, "stream": False, "format": SCHEMA, "keep_alive": "10m",
            "options": {"temperature": 0, "seed": 42, "num_ctx": 2048, "num_predict": 256},
            "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]}


def ask(item_id: str, text: str, timeout: float) -> tuple[str, dict]:
    """Только loopback. Запрос не перенаправляется и не содержит поля tools."""
    body = json.dumps(request_body(item_id, text), ensure_ascii=False).encode("utf8")
    client = http.client.HTTPConnection("127.0.0.1", 11434, timeout=timeout)
    try:
        client.request("POST", "/api/chat", body, {"Content-Type": "application/json"})
        response = client.getresponse()
        if response.status != 200:
            raise ModelError("OLLAMA_UNAVAILABLE")
        raw = response.read(65537)
        if len(raw) > 65536:
            raise ModelError("RESPONSE_LIMIT")
        data = decode_json(raw)
        msg = data["message"]
        if (data.get("model") != MODEL or data.get("done") is not True
                or data.get("done_reason") != "stop" or msg.get("role") != "assistant"
                or msg.get("tool_calls") or not isinstance(msg.get("content"), str)):
            raise ModelError("INVALID_RESPONSE")
        usage = {k: data[k] for k in ("prompt_eval_count", "eval_count", "load_duration")
                 if type(data.get(k)) is int and data[k] >= 0}
        return msg["content"], usage
    except TimeoutError as exc:
        raise ModelError("OLLAMA_TIMEOUT") from exc
    except (OSError, http.client.HTTPException) as exc:
        raise ModelError("OLLAMA_UNAVAILABLE") from exc
    except (KeyError, AttributeError, ValueError, TypeError, RecursionError) as exc:
        raise ModelError("INVALID_RESPONSE") from exc
    finally:
        client.close()
