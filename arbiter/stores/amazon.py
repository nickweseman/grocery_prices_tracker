"""Amazon grocery-delivery adapter: get_offer(option) -> Offer."""
from __future__ import annotations

import random

from arbiter.stores.base import Offer, ParseError, parse_coupon
from arbiter.stores.common import check_page, load_product_page
from arbiter.stores.page_utils import first_match, first_money, first_text

STORE = "amazon"


def product_url(sel: dict, option) -> str:
    return sel["product_url"].format(asin=option.listing_id)


def parse_amazon(page, sel: dict) -> Offer:
    """Read an Amazon product page already loaded in `page`. Raises ParseError."""
    warnings: list[str] = []
    title = first_text(page, sel["title"])

    grocery = first_match(page, sel.get("grocery_offer", []))
    if grocery is not None:
        list_price = first_money(grocery, [".a-price .a-offscreen", *sel["price"]])
    else:
        list_price = first_money(page, sel["price"])

    sns_box = first_match(page, sel["sns_container"])
    sns_price = first_money(page, sel["sns_price"]) if sns_box is not None else None
    if sns_price is not None and list_price == sns_price and sns_box is not None:
        # Price block may be showing the S&S price; look for the one-time price explicitly.
        one_time = first_money(page, ["#oneTimeBuyBox .a-price .a-offscreen", "#newAccordionRow_0 .a-price .a-offscreen"])
        if one_time is not None:
            list_price = one_time

    coupon_text = first_text(page, sel["coupon"])
    coupon = parse_coupon(coupon_text)
    applies_to_sns = None
    if coupon and sns_box is not None:
        sns_coupon = parse_coupon(sns_box.text_content())
        applies_to_sns = sns_coupon is not None
    if coupon_text and "coupon" in coupon_text.lower() and coupon is None:
        warnings.append(f"coupon text not understood: {coupon_text[:80]!r}")
    applies_to_cart = None
    if coupon and any(p in (coupon_text or "").lower() for p in sel.get("sns_only_coupon_text", [])):
        # e.g. "Coupon: 10% off applied at checkout to first order": its Terms say it is for a
        # Subscribe & Save subscription (approved 2026-12-08): S&S price only, never the cart.
        applies_to_cart, applies_to_sns = False, True

    avail_text = (first_text(page, sel["availability"]) or "").lower()
    unavailable = any(p in avail_text for p in sel["unavailable_text"])
    delivery_text = (first_text(page, sel.get("delivery_block", [])) or "").lower()
    if not unavailable and any(p in delivery_text for p in sel.get("undeliverable_text", [])):
        # Same-day slots used up: the price is shown but the item cannot be ordered now.
        unavailable = True
        warnings.append("Amazon says it cannot deliver this item now (same-day slots full)")

    sold_by = first_text(page, sel["sold_by"])
    size_text = first_text(page, sel["size"]) or title

    if list_price is None and sns_price is None:
        if unavailable:
            return Offer(STORE, False, sold_by=sold_by, raw_size_text=size_text, title=title, warnings=warnings)
        raise ParseError("no price found on Amazon page")

    return Offer(
        STORE,
        available=not unavailable,
        list_price=list_price,
        sns_price=sns_price,
        coupon_type=coupon[0] if coupon else None,
        coupon_value=coupon[1] if coupon else None,
        coupon_applies_to_sns=applies_to_sns,
        coupon_applies_to_cart=applies_to_cart,
        sold_by=sold_by,
        raw_size_text=size_text,
        title=title,
        warnings=warnings,
    )


class AmazonAdapter:
    store = STORE

    def __init__(self, page, sel: dict, rng: random.Random | None = None):
        self.page = page
        self.sel = sel
        self.rng = rng or random.Random()

    def get_offer(self, option) -> Offer:
        load_product_page(self.page, product_url(self.sel, option), self.sel, self.rng)
        check_page(self.page, self.sel)
        return parse_amazon(self.page, self.sel)
