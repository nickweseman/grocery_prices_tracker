"""Small helpers for reading text from a Playwright page or locator."""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

from arbiter.stores.base import clean, parse_money


def first_text(scope, selectors: list[str]) -> str | None:
    """Text of the first element matching any selector, in order. Includes visually hidden text."""
    for sel in selectors:
        loc = scope.locator(sel)
        if loc.count() > 0:
            t = clean(loc.first.text_content())
            if t:
                return t
    return None


def first_match(scope, selectors: list[str]):
    for sel in selectors:
        loc = scope.locator(sel)
        if loc.count() > 0:
            return loc.first
    return None


def first_money(scope, selectors: list[str]) -> Decimal | None:
    for sel in selectors:
        loc = scope.locator(sel)
        for i in range(min(loc.count(), 3)):
            m = parse_money(loc.nth(i).text_content())
            if m is not None:
                return m
    return None


def body_text(page) -> str:
    loc = page.locator("body")
    return (loc.text_content() or "") if loc.count() else ""


def script_json(page, selector: str) -> Any | None:
    loc = page.locator(selector)
    if loc.count() == 0:
        return None
    try:
        return json.loads(loc.first.text_content() or "")
    except json.JSONDecodeError:
        return None


def ld_json_products(page) -> list[dict]:
    out: list[dict] = []
    loc = page.locator("script[type='application/ld+json']")
    for i in range(loc.count()):
        try:
            data = json.loads(loc.nth(i).text_content() or "")
        except json.JSONDecodeError:
            continue
        items = data if isinstance(data, list) else data.get("@graph", [data]) if isinstance(data, dict) else []
        out += [d for d in items if isinstance(d, dict) and d.get("@type") == "Product"]
    return out


def dig(d: Any, *keys) -> Any:
    for k in keys:
        if isinstance(d, dict):
            d = d.get(k)
        elif isinstance(d, list) and isinstance(k, int) and -len(d) <= k < len(d):
            d = d[k]
        else:
            return None
    return d
