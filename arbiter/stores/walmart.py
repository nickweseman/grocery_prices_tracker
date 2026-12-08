"""Walmart delivery adapter: get_offer(option) -> Offer.

Reads the embedded Next.js state (script#__NEXT_DATA__) first, then ld+json,
then CSS selectors.
"""
from __future__ import annotations

import random
import re
from decimal import Decimal

from arbiter.stores.base import Offer, ParseError, clean, parse_coupon, parse_money, parse_walmart_cash
from arbiter.stores.common import check_page, load_product_page
from arbiter.stores.page_utils import body_text, dig, first_money, first_text, ld_json_products, script_json

STORE = "walmart"
# Spec names in priority order. "Size" comes last: on many items it holds package dimensions.
SIZE_SPEC_NAMES = (
    "net content statement", "product net content parent", "net content", "total count",
    "count per pack", "count", "net weight", "volume", "size",
)
_DIMENSIONS = re.compile(r"\d\s*x\s*\d.*\b(?:in|inch|inches|cm)\b", re.I)


def product_url(sel: dict, option) -> str:
    return sel["product_url"].format(item_id=option.listing_id)


def _dec(v) -> Decimal | None:
    if v is None or v == "":
        return None
    try:
        return Decimal(str(v))
    except Exception:
        return parse_money(str(v))


def _product_from_next_data(data) -> tuple[dict | None, dict | None]:
    root = dig(data, "props", "pageProps", "initialData", "data")
    if not isinstance(root, dict):
        return None, None
    return root.get("product"), root


def _size_from_json(product: dict, root: dict) -> str | None:
    for crit in product.get("variantCriteria") or []:
        if str(crit.get("name", "")).lower() in SIZE_SPEC_NAMES or "size" in str(crit.get("id", "")).lower():
            for v in crit.get("variantList") or []:
                if v.get("isSelected"):
                    return clean(v.get("name"))
    specs = {str(s.get("name", "")).strip().lower(): clean(s.get("value"))
             for s in dig(root, "idml", "specifications") or [] if isinstance(s, dict)}
    for name in SIZE_SPEC_NAMES:
        v = specs.get(name)
        if v and not _DIMENSIONS.search(v):
            return v
    return None


def parse_walmart(page, sel: dict) -> Offer:
    """Read a Walmart product page already loaded in `page`. Raises ParseError."""
    warnings: list[str] = []
    product, root = _product_from_next_data(script_json(page, sel["next_data"]))

    title = price = sold_by = size_text = None
    available: bool | None = None
    if product:
        title = clean(product.get("name"))
        price = _dec(dig(product, "priceInfo", "currentPrice", "price"))
        status = product.get("availabilityStatus")
        if status:
            available = str(status).upper() == "IN_STOCK"
        sold_by = clean(product.get("sellerDisplayName") or product.get("sellerName"))
        size_text = _size_from_json(product, root or {})

    if price is None:
        for p in ld_json_products(page):
            offers = p.get("offers")
            offers = offers[0] if isinstance(offers, list) and offers else offers
            if isinstance(offers, dict):
                price = _dec(offers.get("price"))
                if available is None and offers.get("availability"):
                    available = str(offers["availability"]).lower().endswith("instock")
            title = title or clean(p.get("name"))
            if price is not None:
                warnings.append("price from ld+json, not page state")
                break

    if price is None:
        price = first_money(page, sel["price"])
        if price is not None:
            warnings.append("price from CSS selector, not page state")

    title = title or first_text(page, sel["title"])
    sold_by = sold_by or first_text(page, sel["sold_by"])
    size_text = size_text or first_text(page, sel["size"]) or title

    text = body_text(page)
    wcash = parse_walmart_cash(first_text(page, sel["walmart_cash"])) or parse_walmart_cash(text)
    coupon = parse_coupon(first_text(page, sel["coupon"]))

    if available is None:
        avail_text = (first_text(page, sel["availability"]) or "").lower()
        available = not any(p in avail_text for p in sel["unavailable_text"])

    if price is None:
        if available is False:
            return Offer(STORE, False, sold_by=sold_by, raw_size_text=size_text, title=title, warnings=warnings)
        raise ParseError("no price found on Walmart page")

    return Offer(
        STORE,
        available=bool(available),
        list_price=price,
        coupon_type=coupon[0] if coupon else None,
        coupon_value=coupon[1] if coupon else None,
        walmart_cash=wcash,
        sold_by=sold_by,
        raw_size_text=size_text,
        title=title,
        warnings=warnings,
    )


class WalmartAdapter:
    store = STORE

    def __init__(self, page, sel: dict, rng: random.Random | None = None):
        self.page = page
        self.sel = sel
        self.rng = rng or random.Random()

    def get_offer(self, option) -> Offer:
        load_product_page(self.page, product_url(self.sel, option), self.sel, self.rng)
        check_page(self.page, self.sel)
        return parse_walmart(self.page, self.sel)
