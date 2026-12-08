"""Item catalog: products (shown as "items") and their store options.

Create, edit, deactivate, delete, CSV import/export, ID extraction from URLs. Each store
listing belongs to exactly one product; a product has at most one active preferred
option per store (making another option preferred turns the old one into an other size).
"""
from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from sqlalchemy import delete, select
from sqlalchemy.orm import Session, selectinload

from arbiter.db.models import CartPlan, Evaluation, IgnoredWarning, Observation, Option, Product
from arbiter.pricing.units import BASE_UNITS

STORES = ("amazon", "walmart")
ROLES = ("preferred", "other")
PRODUCT_FIELDS = ("name", "category", "active", "size_unit", "suggest_larger_threshold",
                  "suggest_smaller_threshold", "notes")
OPTION_FIELDS = ("store", "listing_id", "size", "qty", "role", "active")
CSV_COLUMNS = [
    "product_id", "name", "category", "active", "size_unit", "suggest_larger_threshold",
    "suggest_smaller_threshold", "notes", "option_id", "store", "listing_id", "size", "qty", "role",
    "option_active", "created_at",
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


def extract_listing(store: str, text: str) -> str:
    return extract_asin(text) if store == "amazon" else extract_walmart_id(text)


def _parse_bool(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    if s in ("", "1", "true", "yes", "y"):  # blank means active
        return True
    if s in ("0", "false", "no", "n"):
        return False
    raise ValueError(f"not a true/false value: {v!r}")


def _decimal(v) -> Decimal:
    try:
        return Decimal(str(v).strip())
    except InvalidOperation:
        raise ValueError(f"not a number: {v!r}")


class ProductIn(BaseModel):
    """Validated item fields (from the CLI, a form or a CSV row)."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    category: str | None = None
    active: bool = True
    size_unit: str
    suggest_larger_threshold: Decimal | None = Field(None, ge=0, le=1)
    suggest_smaller_threshold: Decimal | None = Field(None, ge=0, le=1)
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

    @field_validator("suggest_larger_threshold", "suggest_smaller_threshold", mode="before")
    @classmethod
    def _threshold(cls, v):
        """Blank means the config default. Accepts 0.25 or 25%."""
        if v is None or str(v).strip() == "":
            return None
        s = str(v).strip()
        if s.endswith("%"):
            return _decimal(s[:-1]) / 100
        return _decimal(s)


class OptionIn(BaseModel):
    """One listing at one store: validated fields."""

    model_config = ConfigDict(extra="forbid")

    store: str
    listing_id: str
    size: Decimal = Field(gt=0)
    qty: int = Field(1, ge=1)
    role: str = "preferred"
    active: bool = True

    @field_validator("store", mode="before")
    @classmethod
    def _store(cls, v):
        s = str(v).strip().lower()
        if s not in STORES:
            raise ValueError("store must be amazon or walmart")
        return s

    @field_validator("role", mode="before")
    @classmethod
    def _role(cls, v):
        r = "preferred" if v is None or str(v).strip() == "" else str(v).strip().lower()
        if r not in ROLES:
            raise ValueError("role must be preferred or other")
        return r

    @field_validator("size", mode="before")
    @classmethod
    def _size(cls, v):
        return _decimal(v)

    @field_validator("qty", mode="before")
    @classmethod
    def _qty(cls, v):
        return 1 if v is None or str(v).strip() == "" else v

    @field_validator("active", mode="before")
    @classmethod
    def _active(cls, v):
        return _parse_bool(v)

    @model_validator(mode="after")
    def _listing(self):
        self.listing_id = extract_listing(self.store, str(self.listing_id))
        return self


# ---- queries ------------------------------------------------------------------

def list_products(s: Session, include_inactive: bool = True, search: str | None = None) -> list[Product]:
    q = select(Product).options(selectinload(Product.options)).order_by(Product.id)
    if not include_inactive:
        q = q.where(Product.active.is_(True))
    if search:
        q = q.where(Product.name.ilike(f"%{search}%"))
    return list(s.scalars(q))


def get_product(s: Session, product_id: int) -> Product:
    p = s.get(Product, product_id)
    if p is None:
        raise LookupError(f"no item with id {product_id}")
    return p


def get_option(s: Session, option_id: int) -> Option:
    o = s.get(Option, option_id)
    if o is None:
        raise LookupError(f"no option with id {option_id}")
    return o


def find_option(s: Session, store: str, listing_id: str) -> Option | None:
    return s.scalars(select(Option).where(Option.store == store, Option.listing_id == listing_id)).first()


def tracked_options(s: Session, product_ids: list[int] | None = None, store: str | None = None) -> list[Option]:
    """The options a run reads: active options of active products (or of the given products)."""
    q = select(Option).join(Product, Product.id == Option.product_id).order_by(Option.product_id, Option.id)
    if product_ids:
        q = q.where(Option.product_id.in_(product_ids))
    else:
        q = q.where(Product.active.is_(True))
    q = q.where(Option.active.is_(True))
    if store:
        q = q.where(Option.store == store)
    return list(s.scalars(q))


def describe(o: Option) -> str:
    return f"{o.store.title()} {o.listing_id}"


def _listing_taken(s: Session, store: str, listing_id: str, product: Product | None) -> None:
    other = find_option(s, store, listing_id)
    if other is not None:
        where = "this item" if product is not None and other.product_id == product.id else \
            f"item {other.product_id} ({other.product.name})"
        raise ValueError(f"{store.title()} listing {listing_id} is already used by {where}")


def _demote_other_preferred(product: Product, keep: Option) -> None:
    """At most one active preferred option per store: the others at that store become other sizes."""
    if keep.role != "preferred" or not keep.active:
        return
    for o in product.options:
        if o is not keep and o.store == keep.store and o.role == "preferred" and o.active:
            o.role = "other"


# ---- create / edit ------------------------------------------------------------

def add_product(s: Session, data: ProductIn, options: list[OptionIn]) -> Product:
    """Add an item with its options (one or more)."""
    if not options:
        raise ValueError("an item needs at least one store listing")
    seen: set[tuple[str, str]] = set()
    for o in options:
        if (o.store, o.listing_id) in seen:
            raise ValueError(f"{o.store.title()} listing {o.listing_id} is given twice")
        seen.add((o.store, o.listing_id))
        _listing_taken(s, o.store, o.listing_id, None)
    for store in STORES:
        if sum(1 for o in options if o.store == store and o.role == "preferred" and o.active) > 1:
            raise ValueError(f"only one preferred {store.title()} listing per item")
    p = Product(**data.model_dump())
    p.options = [Option(**o.model_dump()) for o in options]
    s.add(p)
    s.commit()
    return p


def update_product(s: Session, product_id: int, **changes: Any) -> Product:
    p = get_product(s, product_id)
    current = {c: getattr(p, c) for c in PRODUCT_FIELDS}
    current.update({k: v for k, v in changes.items() if v is not None})
    data = ProductIn.model_validate(current)
    for k, v in data.model_dump().items():
        setattr(p, k, v)
    s.commit()
    return p


def add_option(s: Session, product_id: int, data: OptionIn) -> Option:
    p = get_product(s, product_id)
    _listing_taken(s, data.store, data.listing_id, p)
    o = Option(**data.model_dump())
    p.options.append(o)
    _demote_other_preferred(p, o)
    s.commit()
    return o


def update_option(s: Session, option_id: int, **changes: Any) -> Option:
    o = get_option(s, option_id)
    current = {c: getattr(o, c) for c in OPTION_FIELDS}
    current.update({k: v for k, v in changes.items() if v is not None})
    data = OptionIn.model_validate(current)
    if (data.store, data.listing_id) != (o.store, o.listing_id):
        other = find_option(s, data.store, data.listing_id)
        if other is not None and other.id != o.id:
            _listing_taken(s, data.store, data.listing_id, o.product)
    for k, v in data.model_dump().items():
        setattr(o, k, v)
    _demote_other_preferred(o.product, o)
    s.commit()
    return o


def delete_option(s: Session, option_id: int) -> None:
    """Remove one listing and its price history. The item's last listing cannot be removed."""
    o = get_option(s, option_id)
    if len(o.product.options) <= 1:
        raise ValueError("this is the item's only listing: delete the item instead")
    _delete_option_rows(s, [option_id])
    s.execute(delete(Option).where(Option.id == option_id))
    s.commit()
    s.expire_all()


def set_active(s: Session, product_id: int, active: bool) -> Product:
    p = get_product(s, product_id)
    p.active = active
    s.commit()
    return p


def _delete_option_rows(s: Session, option_ids: list[int]) -> None:
    for model in (Observation, CartPlan, IgnoredWarning):
        s.execute(delete(model).where(model.option_id.in_(option_ids)))
    for col in (Evaluation.amazon_option_id, Evaluation.walmart_option_id,
                Evaluation.suggest_larger_option_id, Evaluation.suggest_smaller_option_id):
        s.query(Evaluation).filter(col.in_(option_ids)).update({col: None}, synchronize_session=False)


def delete_product(s: Session, product_id: int) -> None:
    """Delete an item, its listings and all of their history."""
    p = get_product(s, product_id)
    ids = [o.id for o in p.options]
    _delete_option_rows(s, ids)
    s.execute(delete(Evaluation).where(Evaluation.product_id == product_id))
    s.execute(delete(Option).where(Option.product_id == product_id))
    s.execute(delete(Product).where(Product.id == product_id))
    s.commit()
    s.expire_all()


# ---- CSV --------------------------------------------------------------------

@dataclass
class ImportResult:
    added: int = 0  # items
    updated: int = 0
    options_added: int = 0
    options_updated: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def _csv_value(v) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, Decimal):
        return f"{v.normalize():f}"
    if isinstance(v, datetime):
        return v.isoformat(sep=" ", timespec="seconds")
    return str(v)


def export_csv(s: Session) -> str:
    """One row per option, with its item's fields."""
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=CSV_COLUMNS, lineterminator="\n")
    w.writeheader()
    for p in list_products(s):
        for o in p.options:
            row = {"product_id": p.id, **{f: getattr(p, f) for f in PRODUCT_FIELDS},
                   "option_id": o.id, **{f: getattr(o, f) for f in OPTION_FIELDS if f != "active"},
                   "option_active": o.active, "created_at": o.created_at}
            w.writerow({k: _csv_value(v) for k, v in row.items()})
    return buf.getvalue()


def _errors(e: ValidationError) -> str:
    return "; ".join(f"{'.'.join(map(str, err['loc'])) or 'row'}: {err['msg']}" for err in e.errors())


def import_csv(s: Session, text: str) -> ImportResult:
    """Import the per-option CSV. All-or-nothing: any bad row aborts.

    Rows with the same `product_id` (or, for new items, the same name) form one item. A row
    with an `option_id` updates that option; otherwise a known listing updates its option (it
    must belong to the same item); otherwise a new option is added.
    """
    result = ImportResult()
    reader = csv.DictReader(io.StringIO(text.lstrip("﻿")))
    if reader.fieldnames is None:
        result.errors.append("file is empty")
        return result
    headers = [h.strip() for h in reader.fieldnames]
    unknown = [h for h in headers if h not in CSV_COLUMNS]
    missing = [c for c in ("name", "size_unit", "store", "listing_id", "size") if c not in headers]
    if unknown:
        result.errors.append(f"unknown columns: {', '.join(unknown)}")
    if missing:
        result.errors.append(f"missing required columns: {', '.join(missing)}")
    if result.errors:
        return result

    # group rows into items
    groups: dict[tuple[str, Any], list[tuple[int, dict]]] = {}
    for line_no, raw in enumerate(reader, start=2):
        row = {(k or "").strip(): (v or "").strip() for k, v in raw.items()}
        if not any(row.values()):
            continue
        if row.get("product_id"):
            try:
                key = ("id", int(row["product_id"]))
            except ValueError:
                result.errors.append(f"line {line_no}: product_id must be a whole number")
                continue
        else:
            key = ("name", row.get("name", "").lower())
        groups.setdefault(key, []).append((line_no, row))
    if result.errors:
        return result

    planned: list[tuple[Product | None, ProductIn, list[tuple[Option | None, OptionIn, datetime | None]]]] = []
    claimed: dict[tuple[str, str], int] = {}
    for key, rows in groups.items():
        first_line, first = rows[0]
        existing: Product | None = None
        if key[0] == "id":
            existing = s.get(Product, key[1])
            if existing is None:
                result.errors.append(f"line {first_line}: no item with product_id {key[1]}")
                continue
        try:
            pdata = ProductIn.model_validate({f: first.get(f) for f in PRODUCT_FIELDS if f in first})
        except ValidationError as e:
            result.errors.append(f"line {first_line}: {_errors(e)}")
            continue
        for line_no, row in rows[1:]:
            for f in ("name", "size_unit"):
                if f in row and row[f].lower() != first.get(f, "").lower():
                    result.errors.append(f"line {line_no}: {f} differs from line {first_line} of the same item")
        opts: list[tuple[Option | None, OptionIn, datetime | None]] = []
        for line_no, row in rows:
            fields = {f: row.get(f) for f in OPTION_FIELDS if f != "active" and f in row}
            if "option_active" in row:
                fields["active"] = row["option_active"]
            try:
                odata = OptionIn.model_validate(fields)
            except (ValidationError, ValueError) as e:
                msg = _errors(e) if isinstance(e, ValidationError) else str(e)
                result.errors.append(f"line {line_no}: {msg}")
                continue
            lk = (odata.store, odata.listing_id)
            if lk in claimed:
                result.errors.append(f"line {line_no}: {odata.store} listing {odata.listing_id} is also on line {claimed[lk]}")
                continue
            claimed[lk] = line_no
            target: Option | None = None
            if row.get("option_id"):
                try:
                    target = s.get(Option, int(row["option_id"]))
                except ValueError:
                    result.errors.append(f"line {line_no}: option_id must be a whole number")
                    continue
                if target is None:
                    result.errors.append(f"line {line_no}: no option with option_id {row['option_id']}")
                    continue
            by_listing = find_option(s, *lk)
            if target is not None and by_listing is not None and by_listing.id != target.id:
                result.errors.append(f"line {line_no}: {lk[0]} listing {lk[1]} already belongs to option {by_listing.id}")
                continue
            target = target or by_listing
            if target is not None and (existing is None or target.product_id != existing.id):
                result.errors.append(f"line {line_no}: {lk[0]} listing {lk[1]} belongs to item {target.product_id}")
                continue
            created = None
            if row.get("created_at"):
                try:
                    created = datetime.fromisoformat(row["created_at"])
                except ValueError:
                    result.errors.append(f"line {line_no}: created_at is not a date/time")
                    continue
            opts.append((target, odata, created))
        # one active preferred option per store, counting the item's options not in the file
        touched = {t.id for t, _, _ in opts if t is not None}
        for store in STORES:
            n = sum(1 for _, d, _ in opts if d.store == store and d.role == "preferred" and d.active)
            if existing is not None:
                n += sum(1 for o in existing.options if o.id not in touched and o.store == store
                         and o.role == "preferred" and o.active)
            if n > 1:
                result.errors.append(f"line {first_line}: {pdata.name} would have {n} preferred {store.title()} listings")
        planned.append((existing, pdata, opts))

    if result.errors:
        return result

    for existing, pdata, opts in planned:
        if existing is None:
            p = Product(**pdata.model_dump())
            created = [c for _, _, c in opts if c]
            if created:
                p.created_at = min(created)
            s.add(p)
            result.added += 1
        else:
            p = existing
            for k, v in pdata.model_dump().items():
                setattr(p, k, v)
            result.updated += 1
        for target, odata, created in opts:
            if target is not None:
                for k, v in odata.model_dump().items():
                    setattr(target, k, v)
                result.options_updated += 1
            else:
                o = Option(**odata.model_dump())
                if created:
                    o.created_at = created
                p.options.append(o)
                result.options_added += 1
    s.commit()
    return result


def import_csv_file(s: Session, path: Path | str) -> ImportResult:
    return import_csv(s, Path(path).read_text(encoding="utf-8-sig"))
