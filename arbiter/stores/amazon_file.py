"""Amazon prices from a list file the user exported from amazon.com (no automated browser).

Amazon's bot check kept stopping the automated product-page read (2026-12-11 to 12-13), so the
user keeps every tracked listing on one Amazon List ("Arbiter") and exports it with a
bookmarklet in their own browser, like the Walmart List:

    ASIN  Product Name  Price  Size  Delivery  Coupon  Availability
    B079M54HW4  Sweet Potatoes (Orange Flesh), 3 lb  $2.88  48 Ounce  —  —  —

Rules (approved 2026-12-12):
- An item whose list entry shows a delivery charge ("$9.95 delivery") counts as unavailable on
  Amazon that day: its usual grocery offer cannot be delivered and only a pricier one is left.
  When most items show a charge, it is a store-wide fee instead, and nothing is marked.
- The list shows coupons ("Extra 10% off when you subscribe", "Save 15%") but not the
  Subscribe & Save price; `carry_sns` adds that from the last product-page read.

The result has the same shape as a Walmart list read (`ListRead`), keyed by ASIN.
"""
from __future__ import annotations

import csv
import io
import re
from datetime import date, datetime, timezone
from decimal import Decimal

from arbiter.stores.base import Offer, ParseError, clean, parse_money
from arbiter.stores.walmart_file import file_date
from arbiter.stores.walmart_list import ListRead

STORE = "amazon"
COLUMNS = {  # normalized header -> field
    "asin": "id",
    "product name": "name", "name": "name",
    "price": "price",
    "size": "size",
    "delivery": "delivery",
    "coupon": "coupon",
    "availability": "availability",
}
REQUIRED = ("id", "price")
_ASIN = re.compile(r"^[A-Z0-9]{10}$")
_EMPTY = {"", "—", "–", "-", "n/a", "none"}
_DELIVERY_FEE = re.compile(r"\$\s*(\d+(?:\.\d{1,2})?)\s*delivery", re.I)
_UNAVAILABLE = re.compile(r"currently unavailable|no longer available|out of stock|unavailable|"
                          r"available from these sellers|cannot be shipped|can't be shipped", re.I)
_PCT = re.compile(r"(\d{1,2}(?:\.\d+)?)\s*%")
_AMT = re.compile(r"\$\s*(\d+(?:\.\d{1,2})?)")
# More than this share of priced items with a delivery charge means a store-wide fee, not
# offers that cannot be delivered (2026-12-11: $4.99 delivery showed on every grocery item).
STORE_WIDE_FEE_SHARE = Decimal("0.5")
DELIVERY_NOTE = "Amazon list shows {fee} delivery: counted as not available today"
STORE_WIDE_NOTE = ("Amazon list showed a delivery charge on {n} of {m} items, which looks like a store-wide "
                   "delivery fee; those items were not marked unavailable")


def _value(text: str | None) -> str:
    t = clean(text) or ""
    return "" if t.lower() in _EMPTY else t


def parse_list_coupon(text: str) -> tuple[str, Decimal, bool, bool] | None:
    """'Extra 10% off when you subscribe' -> ('pct', 0.10, applies to S&S, not to the cart);
    'Save 15%' / 'Save $1.00 with coupon' -> a cart coupon. None when no amount is found."""
    sns_only = "subscribe" in text.lower()
    m = _PCT.search(text)
    if m:
        kind, value = "pct", Decimal(m.group(1)) / 100
    else:
        m = _AMT.search(text)
        if not m:
            return None
        kind, value = "amount", Decimal(m.group(1))
    return kind, value, sns_only, not sns_only


def _size(text: str) -> str | None:
    t = re.sub(r"^\s*size\s*:\s*", "", text, flags=re.I)
    return clean(t)


_FREE_DELIVERY = re.compile(r"\bfree delivery\b", re.I)


def delivery_charge(text: str | None) -> Decimal | None:
    """The delivery charge a delivery message asks for, or None when delivery is free.

    A charge offered only as an alternative after a free window does not count
    (2026-12-14: "FREE delivery Today 11 AM - 2 PM on qualifying orders over $25 Or $4.99
    delivery in 3 hours" showed with over $25 already in the cart; the free slot was open)."""
    if not text:
        return None
    m = _DELIVERY_FEE.search(text)
    if not m or Decimal(m.group(1)) <= 0:
        return None
    free = _FREE_DELIVERY.search(text)
    if free and free.start() < m.start():
        return None
    return Decimal(m.group(1))


def _offer(row: dict[str, str]) -> tuple[Offer, Decimal | None]:
    """The offer and the delivery charge shown, if any (applied once the whole list is known)."""
    warnings: list[str] = []
    name = _value(row.get("name")) or None
    price_text = _value(row.get("price"))
    price = parse_money(price_text) if price_text else None
    if price is None and price_text and re.fullmatch(r"\d+(?:\.\d{1,2})?", price_text):
        price = Decimal(price_text)
    availability = _value(row.get("availability"))
    unavailable = bool(availability and _UNAVAILABLE.search(availability))
    if price is None and not unavailable:
        warnings.append(f"no price in the Amazon list file ({price_text or 'blank'})")
    if unavailable:
        warnings.append(f"Amazon list: {availability[:80]}")

    delivery = _value(row.get("delivery"))
    fee = delivery_charge(delivery)

    coupon = None
    coupon_text = _value(row.get("coupon"))
    if coupon_text:
        coupon = parse_list_coupon(coupon_text)
        if coupon is None:
            warnings.append(f"coupon text not understood: {coupon_text[:80]!r}")

    size_text = _value(row.get("size"))
    offer = Offer(
        STORE,
        available=price is not None and not unavailable,
        list_price=price,
        coupon_type=coupon[0] if coupon else None,
        coupon_value=coupon[1] if coupon else None,
        coupon_applies_to_sns=coupon[2] if coupon else None,
        coupon_applies_to_cart=coupon[3] if coupon else None,
        raw_size_text=_size(size_text) if size_text else None,
        title=name,
        warnings=warnings,
    )
    return offer, fee


def parse_amazon_list_file(text: str, filename: str | None = None, today: date | None = None) -> ListRead:
    """Parse the exported list. Raises ParseError when the file is not an Amazon list export."""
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
            "not an Amazon list export: the first line needs the columns ASIN and Price "
            f"(found: {', '.join(h.strip() for h in rows[0])[:200]})"
        )

    read = ListRead({}, None)
    fees: dict[str, Decimal] = {}
    bad: list[int] = []
    for n, cells in enumerate(rows[1:], start=2):
        row = {f: cells[i].strip() for i, f in enumerate(header) if f and i < len(cells)}
        asin = row.get("id", "").upper()
        if not _ASIN.match(asin):
            bad.append(n)
            continue
        if asin in read.offers:
            read.warnings.append(f"Amazon item {asin} appears more than once in the file; the first is used")
            continue
        offer, fee = _offer(row)
        read.offers[asin] = offer
        read.names[asin] = row.get("name", "")
        if delivery := _value(row.get("delivery")):
            read.delivery[asin] = delivery
        if fee is not None:
            fees[asin] = fee
    if not read.offers:
        raise ParseError("no items found in the file")
    if bad:
        read.warnings.append(f"Amazon list file: {len(bad)} line(s) without an ASIN were skipped "
                             f"(line {', '.join(map(str, bad[:5]))}{'…' if len(bad) > 5 else ''})")

    priced = sum(1 for o in read.offers.values() if o.list_price is not None)
    if fees and priced and Decimal(len(fees)) / priced > STORE_WIDE_FEE_SHARE:
        read.warnings.append(STORE_WIDE_NOTE.format(n=len(fees), m=priced))
    else:
        for asin, fee in fees.items():
            o = read.offers[asin]
            if o.available:
                o.available = False
                o.warnings.append(DELIVERY_NOTE.format(fee=f"${fee:.2f}"))

    read.line_item_count = len(read.offers)
    d = file_date(filename)
    current = {today} if today else {date.today(), datetime.now(timezone.utc).date()}
    if d and d not in current:
        read.warnings.append(f"Amazon prices come from a list file dated {d.isoformat()}, not today")
    return read
