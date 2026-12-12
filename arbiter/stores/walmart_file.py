"""Walmart prices from a list file the user exported from walmart.com (no automated browser).

The user's bookmarklet saves every page of their Walmart List as tab-separated text:

    Walmart ID  Product Name  Price  Stock Status  Walmart Cash
    10543665    Great Value Whole Red Raspberries, 12 oz (Frozen)  $3.96  In Stock  —

The result has the same shape as a read of the list page (`ListRead`), so a run treats
it exactly like the automated Walmart list read.
"""
from __future__ import annotations

import csv
import io
import re
from datetime import date, datetime, timezone

from arbiter.stores.base import Offer, ParseError, clean, parse_money
from arbiter.stores.walmart_list import STORE, ListRead

COLUMNS = {  # normalized header -> field
    "walmart id": "id", "item id": "id", "id": "id",
    "product name": "name", "name": "name",
    "price": "price",
    "stock status": "stock", "stock": "stock", "availability": "stock",
    "walmart cash": "cash",
}
REQUIRED = ("id", "price")
_ID = re.compile(r"^\d{1,15}$")
_MUST_BUY = re.compile(r"must\s+buy\s+(\d+)", re.I)
_FILE_DATE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_EMPTY = {"", "—", "–", "-", "n/a", "none"}


def file_date(filename: str | None) -> date | None:
    """The date in a name like Walmart-List-2026-12-07.tsv, if any."""
    m = _FILE_DATE.search(filename or "")
    if not m:
        return None
    try:
        return date(int(m[1]), int(m[2]), int(m[3]))
    except ValueError:
        return None


def _stock(text: str) -> bool | None:
    t = text.strip().lower()
    if t in ("in stock", "available"):
        return True
    if t in ("out of stock", "unavailable", "not available"):
        return False
    return None


def _offer(row: dict[str, str]) -> Offer:
    warnings: list[str] = []
    name = clean(row.get("name"))
    price = parse_money(row.get("price"))
    in_stock = _stock(row.get("stock", "In Stock"))  # no stock column: the price alone decides
    if price is None:
        warnings.append(f"no price in the Walmart list file ({row.get('price') or 'blank'})")
    if in_stock is None:
        warnings.append(f"stock status not understood: {row.get('stock') or 'blank'}")
    elif not in_stock:
        warnings.append("out of stock on the Walmart list")

    cash = None
    cash_text = (row.get("cash") or "").strip()
    if cash_text.lower() not in _EMPTY:
        amount = parse_money(cash_text)
        need = _MUST_BUY.search(cash_text)
        if amount is None:
            warnings.append(f"Walmart Cash not understood: {cash_text[:60]}")
        elif need and int(need[1]) > 1:
            # A multi-buy condition: not applied to a single unit's price, so the comparison stays honest.
            warnings.append(f"Walmart Cash {cash_text[:60]} not applied (needs buying {need[1]})")
        else:
            cash = amount

    return Offer(
        STORE,
        available=bool(in_stock) and price is not None,
        list_price=price,
        walmart_cash=cash,
        raw_size_text=name,  # Walmart names include the size, e.g. "..., 32 fl oz"
        title=name,
        warnings=warnings,
    )


def parse_walmart_list_file(text: str, filename: str | None = None, today: date | None = None) -> ListRead:
    """Parse the exported list. Raises ParseError when the file is not a Walmart list export."""
    text = text.lstrip("﻿")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        raise ParseError("the file is empty")
    delimiter = "\t" if "\t" in lines[0] else ","
    rows = list(csv.reader(io.StringIO("\n".join(lines)), delimiter=delimiter))
    header = [COLUMNS.get(h.strip().lower()) for h in rows[0]]
    missing = [c for c in REQUIRED if c not in header]
    if missing:
        raise ParseError(
            "not a Walmart list export: the first line needs the columns Walmart ID and Price "
            f"(found: {', '.join(h.strip() for h in rows[0])[:200]})"
        )

    read = ListRead({}, None)
    bad: list[int] = []
    for n, cells in enumerate(rows[1:], start=2):
        row = {f: cells[i].strip() for i, f in enumerate(header) if f and i < len(cells)}
        item_id = row.get("id", "")
        if not _ID.match(item_id):
            bad.append(n)
            continue
        if item_id in read.offers:
            read.warnings.append(f"Walmart item {item_id} appears more than once in the file; the first is used")
            continue
        read.offers[item_id] = _offer(row)
        read.names[item_id] = row.get("name", "")
    if not read.offers:
        raise ParseError("no items found in the file")
    if bad:
        read.warnings.append(f"Walmart list file: {len(bad)} line(s) without a Walmart ID were skipped "
                             f"(line {', '.join(map(str, bad[:5]))}{'…' if len(bad) > 5 else ''})")
    read.line_item_count = len(read.offers)
    d = file_date(filename)
    # The bookmarklet now names the file with the local date and time; older exports used the
    # UTC date, which is already tomorrow on a US evening, so accept that date too.
    current = {today} if today else {date.today(), datetime.now(timezone.utc).date()}
    if d and d not in current:
        read.warnings.append(f"Walmart prices come from a list file dated {d.isoformat()}, not today")
    return read


class FileListAdapter:
    """Stands in for a store's list page in a run: the list was already read from a file."""

    page = None

    def __init__(self, read: ListRead, store: str = STORE):
        self.read = read
        self.store = store

    def read_list(self) -> ListRead:
        return self.read
