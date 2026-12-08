"""Item catalog: create, edit, deactivate, delete, CSV import/export, ID extraction."""
from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from arbiter.db.models import CartPlan, Evaluation, IgnoredWarning, Item, Observation
from arbiter.pricing.units import BASE_UNITS

CSV_COLUMNS = [
    "id", "name", "category", "active", "amazon_asin", "walmart_item_id",
    "amazon_size", "walmart_size", "size_unit", "default_qty", "notes", "created_at",
]

_ASIN_RE = re.compile(r"^[A-Z0-9]{10}$")
_ASIN_URL_RE = re.compile(r"/(?:dp|gp/product|gp/aw/d|product)/([A-Z0-9]{10})(?:[/?#]|$)", re.I)
_WALMART_URL_RE = re.compile(r"/ip/(?:[^/?#]+/)?(\d+)(?:[/?#]|$)")


def extract_asin(text: str) -> str:
    """Accept an ASIN or any Amazon product URL and return the 10-character ASIN."""
    t = text.strip()
    if _ASIN_RE.match(t.upper()) and "/" not in t:
        return t.upper()
    m = _ASIN_URL_RE.search(t)
    if m:
        return m.group(1).upper()
    raise ValueError(f"no Amazon ASIN found in {text!r}")


def extract_walmart_id(text: str) -> str:
    """Accept a Walmart item ID or product URL (/ip/<slug>/<id>) and return the numeric ID."""
    t = text.strip()
    if t.isdigit():
        return t
    m = _WALMART_URL_RE.search(t)
    if m:
        return m.group(1)
    raise ValueError(f"no Walmart item ID found in {text!r}")


def _parse_bool(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    if s in ("", "1", "true", "yes", "y"):  # blank means active
        return True
    if s in ("0", "false", "no", "n"):
        return False
    raise ValueError(f"not a true/false value: {v!r}")


class ItemIn(BaseModel):
    """Validated item fields (from the CLI or a CSV row)."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    category: str | None = None
    active: bool = True
    amazon_asin: str
    walmart_item_id: str
    amazon_size: Decimal = Field(gt=0)
    walmart_size: Decimal = Field(gt=0)
    size_unit: str
    default_qty: int = Field(1, ge=1)
    notes: str | None = None

    @field_validator("name")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("name is required")
        return v

    @field_validator("category", "notes", mode="before")
    @classmethod
    def _blank_none(cls, v):
        return None if v is None or str(v).strip() == "" else str(v).strip()

    @field_validator("amazon_asin", mode="before")
    @classmethod
    def _asin(cls, v):
        return extract_asin(str(v))

    @field_validator("walmart_item_id", mode="before")
    @classmethod
    def _wid(cls, v):
        return extract_walmart_id(str(v))

    @field_validator("size_unit", mode="before")
    @classmethod
    def _unit(cls, v):
        u = str(v).strip().lower().replace(" ", "_")
        u = {"ct": "count", "floz": "fl_oz", "fl.oz": "fl_oz", "fl._oz": "fl_oz"}.get(u, u)
        if u not in BASE_UNITS:
            raise ValueError(f"size_unit must be one of {', '.join(BASE_UNITS)}")
        return u

    @field_validator("active", mode="before")
    @classmethod
    def _active(cls, v):
        return _parse_bool(v)

    @field_validator("default_qty", mode="before")
    @classmethod
    def _qty(cls, v):
        return 1 if v is None or str(v).strip() == "" else v

    @field_validator("amazon_size", "walmart_size", mode="before")
    @classmethod
    def _size(cls, v):
        try:
            return Decimal(str(v).strip())
        except InvalidOperation:
            raise ValueError(f"not a number: {v!r}")


# ---- CRUD -------------------------------------------------------------------

def list_items(s: Session, include_inactive: bool = True, search: str | None = None) -> list[Item]:
    q = select(Item).order_by(Item.id)
    if not include_inactive:
        q = q.where(Item.active.is_(True))
    if search:
        q = q.where(Item.name.ilike(f"%{search}%"))
    return list(s.scalars(q))


def get_item(s: Session, item_id: int) -> Item:
    item = s.get(Item, item_id)
    if item is None:
        raise LookupError(f"no item with id {item_id}")
    return item


def find_pair(s: Session, asin: str, wid: str) -> Item | None:
    return s.scalars(select(Item).where(Item.amazon_asin == asin, Item.walmart_item_id == wid)).first()


def add_item(s: Session, data: ItemIn) -> Item:
    if find_pair(s, data.amazon_asin, data.walmart_item_id):
        raise ValueError(f"item pair {data.amazon_asin} / {data.walmart_item_id} already exists")
    item = Item(**data.model_dump())
    s.add(item)
    s.commit()
    return item


def update_item(s: Session, item_id: int, **changes: Any) -> Item:
    item = get_item(s, item_id)
    current = {c: getattr(item, c) for c in ItemIn.model_fields}
    current.update({k: v for k, v in changes.items() if v is not None})
    data = ItemIn.model_validate(current)
    other = find_pair(s, data.amazon_asin, data.walmart_item_id)
    if other is not None and other.id != item.id:
        raise ValueError(f"item pair already exists as id {other.id}")
    for k, v in data.model_dump().items():
        setattr(item, k, v)
    s.commit()
    return item


def set_active(s: Session, item_id: int, active: bool) -> Item:
    item = get_item(s, item_id)
    item.active = active
    s.commit()
    return item


def delete_item(s: Session, item_id: int) -> None:
    """Delete an item and all of its history (observations, evaluations, cart plans)."""
    get_item(s, item_id)
    for model in (Observation, Evaluation, CartPlan, IgnoredWarning):
        s.execute(delete(model).where(model.item_id == item_id))
    s.execute(delete(Item).where(Item.id == item_id))
    s.commit()


# ---- CSV --------------------------------------------------------------------

@dataclass
class ImportResult:
    added: int = 0
    updated: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def export_csv(s: Session) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=CSV_COLUMNS, lineterminator="\n")
    w.writeheader()
    for it in list_items(s):
        row = {c: getattr(it, c) for c in CSV_COLUMNS}
        row["active"] = "true" if it.active else "false"
        row["created_at"] = it.created_at.isoformat(sep=" ", timespec="seconds")
        w.writerow({k: "" if v is None else v for k, v in row.items()})
    return buf.getvalue()


def import_csv(s: Session, text: str) -> ImportResult:
    """Import rows with the same columns as `items`. All-or-nothing: any bad row aborts.

    A row with an `id` that exists updates that item; otherwise a row whose
    ASIN + Walmart ID pair exists updates it; otherwise a new item is added.
    `created_at` is kept from the file when given for new items, else set to now.
    """
    result = ImportResult()
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    if reader.fieldnames is None:
        result.errors.append("file is empty")
        return result
    headers = [h.strip() for h in reader.fieldnames]
    unknown = [h for h in headers if h not in CSV_COLUMNS]
    missing = [c for c in ("name", "amazon_asin", "walmart_item_id", "amazon_size", "walmart_size", "size_unit") if c not in headers]
    if unknown:
        result.errors.append(f"unknown columns: {', '.join(unknown)}")
    if missing:
        result.errors.append(f"missing required columns: {', '.join(missing)}")
    if result.errors:
        return result

    planned: list[tuple[int, Item | None, ItemIn, datetime | None]] = []
    seen_pairs: dict[tuple[str, str], int] = {}
    for line_no, raw in enumerate(reader, start=2):
        row = {(k or "").strip(): (v or "").strip() for k, v in raw.items()}
        if not any(row.values()):
            continue
        fields = {k: v for k, v in row.items() if k in ItemIn.model_fields}
        try:
            data = ItemIn.model_validate(fields)
        except ValidationError as e:
            msgs = "; ".join(f"{'.'.join(map(str, err['loc']))}: {err['msg']}" for err in e.errors())
            result.errors.append(f"line {line_no}: {msgs}")
            continue
        pair = (data.amazon_asin, data.walmart_item_id)
        if pair in seen_pairs:
            result.errors.append(f"line {line_no}: duplicate of line {seen_pairs[pair]} ({pair[0]} / {pair[1]})")
            continue
        seen_pairs[pair] = line_no

        existing: Item | None = None
        if row.get("id"):
            try:
                existing = s.get(Item, int(row["id"]))
            except ValueError:
                result.errors.append(f"line {line_no}: id must be a whole number")
                continue
        by_pair = find_pair(s, *pair)
        if existing is not None and by_pair is not None and by_pair.id != existing.id:
            result.errors.append(f"line {line_no}: {pair[0]} / {pair[1]} already belongs to item {by_pair.id}")
            continue
        if existing is None:
            existing = by_pair
        created = None
        if row.get("created_at"):
            try:
                created = datetime.fromisoformat(row["created_at"])
            except ValueError:
                result.errors.append(f"line {line_no}: created_at is not a date/time")
                continue
        planned.append((line_no, existing, data, created))

    if result.errors:
        return result

    for _, existing, data, created in planned:
        if existing is not None:
            for k, v in data.model_dump().items():
                setattr(existing, k, v)
            result.updated += 1
        else:
            item = Item(**data.model_dump())
            if created:
                item.created_at = created
            s.add(item)
            result.added += 1
    s.commit()
    return result


def import_csv_file(s: Session, path: Path | str) -> ImportResult:
    return import_csv(s, Path(path).read_text(encoding="utf-8-sig"))
