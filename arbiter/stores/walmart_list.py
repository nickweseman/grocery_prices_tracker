"""Walmart list-page reader: every tracked item's price from ONE page load.

Walmart's bot check blocks the automated browser on the second product page, so
instead of visiting each product page the app loads one Walmart List that holds
all tracked items and reads every price from it.

The page embeds the list in script#__NEXT_DATA__ at
props.pageProps.initialData.data.shoppingListDetails. Walmart serves 20 items per
page and the list is paginated (numbered pages), so this reads page 1 only; any items
the page fetches for itself while scrolling are still picked up. If fewer items are
read than the list holds, the result says so. Longer lists use the Walmart List upload
(stores/walmart_file.py).
"""
from __future__ import annotations

import json
import random
import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from arbiter.stores.base import Offer, ParseError, clean, parse_walmart_cash
from arbiter.stores.common import check_page
from arbiter.stores.page_utils import dig, script_json

STORE = "walmart"
NAV_TIMEOUT_MS = 45_000
MAX_SCROLLS = 6
_MONEY_IN_JSON = re.compile(r"\$\s*(\d+(?:\.\d{1,2})?)")


@dataclass
class ListRead:
    offers: dict[str, Offer]  # keyed by Walmart item ID (usItemId)
    line_item_count: int | None
    names: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    # Amazon list exports only: each item's Delivery text as shown, for the slot state.
    delivery: dict[str, str] = field(default_factory=dict)


def _dec(v: Any) -> Decimal | None:
    if v is None or v == "":
        return None
    try:
        return Decimal(str(v))
    except Exception:
        return None


def _walmart_cash(rewards: Any, warnings: list[str]) -> Decimal | None:
    """Walmart Cash shows up under `rewards`. Its exact shape is not yet confirmed on a live
    page, so read a dollar amount from any text in it and keep the raw value as a warning."""
    if not rewards:
        return None
    raw = json.dumps(rewards)
    amount = parse_walmart_cash(raw)
    if amount is None:
        for key in ("rewardAmount", "amount", "value", "cashBackAmount"):
            found = _find_key(rewards, key)
            if isinstance(found, (int, float, str)) and _dec(found) is not None:
                amount = _dec(found)
                break
    if amount is None:
        m = _MONEY_IN_JSON.search(raw)
        amount = _dec(m.group(1)) if m else None
    warnings.append(f"rewards on list item (check Walmart Cash = {amount}): {raw[:160]}")
    return amount


def _find_key(o: Any, key: str) -> Any:
    if isinstance(o, dict):
        if key in o:
            return o[key]
        for v in o.values():
            r = _find_key(v, key)
            if r is not None:
                return r
    elif isinstance(o, list):
        for v in o:
            r = _find_key(v, key)
            if r is not None:
                return r
    return None


def offer_from_list_item(li: dict) -> tuple[str, Offer] | None:
    p = li.get("product") or {}
    item_id = str(p.get("usItemId") or "").strip()
    if not item_id:
        return None
    warnings: list[str] = []
    name = clean(p.get("name"))
    status = str(dig(p, "availabilityStatusV2", "value") or p.get("availabilityStatus") or "").upper()
    price = _dec(dig(p, "priceInfo", "currentPrice", "price"))
    available = status == "IN_STOCK" and price is not None
    if status and status != "IN_STOCK":
        warnings.append(f"Walmart status {status}")
    if status == "IN_STOCK" and price is None:
        warnings.append("in stock but no price on list")
    if p.get("promoDiscount"):
        warnings.append(f"promo discount on list item (not applied): {json.dumps(p['promoDiscount'])[:160]}")
    cash = _walmart_cash(p.get("rewards"), warnings)
    return item_id, Offer(
        STORE,
        available=available,
        list_price=price,
        walmart_cash=cash,
        sold_by=None,
        raw_size_text=name,  # Walmart names include the size, e.g. "..., 32 fl oz"
        title=name,
        warnings=warnings,
    )


def list_items_from(data: Any) -> list[dict]:
    """listItems from __NEXT_DATA__ or from one of the page's own JSON responses."""
    sld = dig(data, "props", "pageProps", "initialData", "data", "shoppingListDetails")
    if sld is None:
        sld = _find_key(data, "shoppingListDetails")
    items = dig(sld, "items", "listItems")
    return items if isinstance(items, list) else []


def parse_walmart_list(page, sel: dict, extra_payloads: list[Any] = ()) -> ListRead:
    data = script_json(page, sel["next_data"])
    if data is None:
        raise ParseError("Walmart list page has no page data (__NEXT_DATA__)")
    sld = dig(data, "props", "pageProps", "initialData", "data", "shoppingListDetails")
    if sld is None:
        raise ParseError("Walmart page is not a list page (no shoppingListDetails)")
    count = dig(sld, "list", "lineItemCount")
    read = ListRead({}, int(count) if isinstance(count, int) else None)
    for li in [*list_items_from(data), *(x for payload in extra_payloads for x in list_items_from(payload))]:
        r = offer_from_list_item(li)
        if r and r[0] not in read.offers:
            read.offers[r[0]] = r[1]
            read.names[r[0]] = r[1].title or ""
    if read.line_item_count is not None and len(read.offers) < read.line_item_count:
        read.warnings.append(
            f"Walmart list holds {read.line_item_count} items but only {len(read.offers)} were read "
            "(Walmart shows 20 per page)"
        )
    return read


def needs_more(read: ListRead) -> bool:
    """True when the list holds more items than have been read so far."""
    return read.line_item_count is not None and len(read.offers) < read.line_item_count


class WalmartListAdapter:
    store = STORE

    def __init__(self, page, sel: dict, list_url: str, rng: random.Random | None = None):
        self.page = page
        self.sel = sel
        self.list_url = list_url
        self.rng = rng or random.Random()

    def read_list(self) -> ListRead:
        payloads: list[Any] = []

        def on_response(resp):
            try:
                if "json" in (resp.headers.get("content-type") or "") and "walmart.com" in resp.url:
                    body = resp.json()
                    if list_items_from(body):
                        payloads.append(body)
            except Exception:
                pass

        self.page.on("response", on_response)
        try:
            self.page.goto(self.list_url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
            self.page.wait_for_timeout(self.rng.uniform(2500, 4000))
            check_page(self.page, self.sel)
            read = parse_walmart_list(self.page, self.sel, payloads)
            if not needs_more(read):
                return read  # whole list already loaded: no scrolling at all
            # Longer lists load more items as the page is scrolled. Scroll only while that
            # is still bringing in new items, and stop at the bottom of the page.
            for _ in range(MAX_SCROLLS):
                before = len(read.offers)
                self.page.mouse.wheel(0, self.rng.randint(700, 1100))
                self.page.wait_for_timeout(self.rng.uniform(1500, 3000))
                read = parse_walmart_list(self.page, self.sel, payloads)
                if not needs_more(read):
                    break
                at_bottom = self.page.evaluate(
                    "() => window.innerHeight + window.scrollY >= document.body.scrollHeight - 4")
                if at_bottom and len(read.offers) == before:
                    break
            check_page(self.page, self.sel)
            return read
        finally:
            self.page.remove_listener("response", on_response)
