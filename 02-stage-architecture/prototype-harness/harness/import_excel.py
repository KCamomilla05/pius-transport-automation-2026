"""Чтение ограниченного шаблона реестров. Никаких изменений в Excel."""
from __future__ import annotations

from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Annotated, Literal
from zipfile import ZipFile

from openpyxl import load_workbook
from pydantic import Field, ValidationError, field_validator

from data.generate_sample_data import HEADER_ROW, HEADERS, SHEET
from mcp_servers.schemas import (
    ID, MAX_ORDERS, Dimensions, Equipment, CargoGroup, GeocodeInput, Order,
    Positive, StrictModel, Temperature, Window,
)

FILE_LIMIT = 2 * 1024 * 1024
MAX_ROWS = 1000


class ImportFailure(ValueError):
    """Сообщение о документе, безопасное для показа в консоли."""


class Position(StrictModel):
    source: Literal["supply", "sales"]
    excel_row: Positive
    order_id: ID
    line_no: Positive
    counterparty: Annotated[str, Field(min_length=1, max_length=200)]
    destination: GeocodeInput
    warehouse_id: ID
    quantity: Positive
    mass_kg: Positive
    volume_l: Positive
    dimensions: Dimensions
    cargo_group: CargoGroup
    temperature: Temperature
    equipment: list[Equipment]
    window: Window
    service_min: Annotated[int, Field(ge=0, le=180)]
    indivisible: bool
    comment: Annotated[str, Field(max_length=500)]

    @field_validator("equipment")
    @classmethod
    def unique(cls, value):
        if len(set(value)) != len(value):
            raise ValueError("duplicate equipment")
        return value

    @field_validator("indivisible")
    @classmethod
    def whole(cls, value):
        if not value:
            raise ValueError("only whole positions")
        return value

    @property
    def key(self) -> str:
        return f"{self.source}-{self.order_id}-{self.line_no}"

    @property
    def ref(self) -> str:
        return f"{self.source}_orders.xlsx/{SHEET}/U{self.excel_row}"

    def to_order(self, location_id: str) -> Order:
        # Масса и объём в шаблоне заданы на позицию целиком.
        attrs = self.model_dump(exclude={"comment", "destination", "counterparty", "quantity"})
        return Order(**attrs, file_name=f"{self.source}_orders.xlsx", sheet=SHEET,
                     location_id=location_id)


def _read_book(path: Path, source: str, day: str) -> list[tuple]:
    """Лимиты до распаковки, далее ограниченное чтение фактических строк."""
    with path.open("rb") as stream:
        data = stream.read(FILE_LIMIT + 1)
    if len(data) > FILE_LIMIT:
        raise ImportFailure("Размер файла превышает 2 МиБ")
    with ZipFile(BytesIO(data)) as archive:
        parts = archive.infolist()
        if len(parts) > 128 or sum(i.file_size for i in parts) > 8 * FILE_LIMIT:
            raise ImportFailure("Превышен лимит распаковки Excel")
        if any(i.flag_bits & 1 or i.filename.lower().endswith(".bin")
               or i.filename.startswith("xl/externalLinks/") for i in parts):
            raise ImportFailure("Недопустимые вложения, внешние ссылки или шифрование")
    book = load_workbook(BytesIO(data), read_only=True, data_only=False, keep_links=False)
    try:
        if SHEET not in book.sheetnames:
            raise ImportFailure("Нет листа Orders")
        sheet = book[SHEET]
        sheet.reset_dimensions()
        rows = []
        for index, cells in enumerate(sheet.iter_rows(), 1):
            if index > HEADER_ROW + MAX_ROWS or len(cells) > len(HEADERS):
                raise ImportFailure("Превышен размер листа Orders")
            rows.append(cells)
        if len(rows) < HEADER_ROW or tuple(c.value for c in rows[HEADER_ROW - 1]) != HEADERS:
            raise ImportFailure("Нарушен заголовок A10:U10")
        if not rows[0] or rows[0][0].value != f"Учебный реестр: {source}":
            raise ImportFailure("Источник в A1 не совпадает с именем файла")
        if not rows[1] or rows[1][0].value != f"Рабочая дата: {day}":
            raise ImportFailure("Рабочая дата в A2 не совпадает с датой парка")
        return rows[HEADER_ROW:]
    finally:
        book.close()


def _position(cells: tuple, source: str, index: int) -> Position:
    if any(c.data_type in ("f", "e") for c in cells):
        raise ImportFailure("Формула или ошибка Excel")
    values = [c.value.strip() if isinstance(c.value, str) and column != "comment" else c.value
              for column, c in zip(HEADERS, cells)]
    raw = dict(zip(HEADERS, values + [None] * (len(HEADERS) - len(values))))
    for col, value in raw.items():
        if col not in ("equipment", "comment") and value in (None, ""):
            raise ImportFailure("Нет адреса" if col == "address" else f"Не заполнено поле {col}")
    if raw["comment"] is None:
        raw["comment"] = ""
    equipment = raw["equipment"]
    if equipment is not None and not isinstance(equipment, str):
        raise ImportFailure("Некорректное оборудование")
    raw["equipment"] = [s.strip() for s in equipment.split(",")] if equipment else []
    return Position(
        source=source, excel_row=index,
        destination=GeocodeInput(address=raw.pop("address"), locality=raw.pop("locality")),
        dimensions=Dimensions(**{k: raw.pop(k) for k in ("length_mm", "width_mm", "height_mm")}),
        temperature=Temperature(min_c=raw.pop("temp_min_c"), max_c=raw.pop("temp_max_c")),
        window=Window(start_min=raw.pop("window_start_min"), end_min=raw.pop("window_end_min")),
        **raw,
    )


@dataclass
class Registry:
    day: str
    warehouses: set[str]
    positions: dict[str, Position] = field(default_factory=dict)
    issues: list[dict] = field(default_factory=list)
    conflicts: set[str] = field(default_factory=set)

    def load(self, path: Path) -> int:
        source = {"supply_orders.xlsx": "supply", "sales_orders.xlsx": "sales"}.get(path.name)
        if not source:
            raise ImportFailure("Ожидается supply_orders.xlsx или sales_orders.xlsx")
        try:
            rows = _read_book(path, source, self.day)
        except ImportFailure as exc:
            raise ImportFailure(f"{path.name}: {exc}") from exc
        except Exception as exc:
            # ZIP, XML и повреждённые части книги имеют разные типы исключений.
            raise ImportFailure(f"{path.name}: не удалось открыть книгу Excel") from exc

        def issue(number, code, message):
            self.issues.append(dict(file=path.name, sheet=SHEET, row=number, code=code, message=message))

        previous = set(self.positions)
        for index, cells in enumerate(rows, HEADER_ROW + 1):
            if all(c.value is None for c in cells):
                continue
            try:
                pos = _position(cells, source, index)
                if pos.warehouse_id not in self.warehouses:
                    raise ImportFailure("Неизвестный склад")
            except (ImportFailure, ValidationError) as exc:
                if isinstance(exc, ValidationError):
                    first = exc.errors(include_input=False)[0]
                    field_name = first["loc"][0] if first["loc"] else exc.title
                    issue(index, "INVALID_FIELD", f"Недопустимое значение или границы ({field_name})")
                else:
                    issue(index, "INVALID_ROW", str(exc))
                continue
            old = self.positions.get(pos.key)
            if old and old.model_copy(update={"excel_row": index}) == pos:
                issue(index, "DUPLICATE", "Повтор позиции пропущен")
            elif old or pos.key in self.conflicts:
                if old:
                    issue(old.excel_row, "CONFLICT", "Разные данные под одним ключом")
                    del self.positions[pos.key]
                self.conflicts.add(pos.key)
                issue(index, "CONFLICT", "Разные данные под одним ключом")
            else:
                self.positions[pos.key] = pos
        return len(self.positions.keys() - previous)

    def check_size(self) -> None:
        if len(self.positions) > MAX_ORDERS:
            raise ImportFailure(f"В учебном расчёте допускается до {MAX_ORDERS} позиций")
