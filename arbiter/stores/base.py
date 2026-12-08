"""Shared store-adapter types: Offer, errors, text parsing helpers, selectors.yaml loader."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal

import yaml

from arbiter.config import PROJECT_ROOT

DEFAULT_SELECTORS_PATH = PROJECT_ROOT / "selectors.yaml"

StoreName = Literal["amazon", "walmart"]


class StoreError(Exception):
    """Base for adapter failures."""


class Blocked(StoreError):
    """A CAPTCHA / robot check / press-and-hold page was shown. Never solved."""


class SignedOut(StoreError):
    """The account header shows the session is signed out, or a sign-in wall appeared."""


class ParseError(StoreError):
    """The page loaded but the price could not be read."""


@dataclass
class Offer:
    store: StoreName
    available: bool
    list_price: Decimal | None = None
    sns_price: Decimal | None = None
    coupon_type: Literal["pct", "amount"] | None = None
    coupon_value: Decimal | None = None  # pct as a fraction: 0.15 = 15%
    coupon_applies_to_sns: bool | None = None
    coupon_applies_to_cart: bool | None = None  # False: Subscribe & Save-only coupon
    walmart_cash: Decimal | None = None
    sold_by: str | None = None
    raw_size_text: str | None = None
    title: str | None = None
    warnings: list[str] = field(default_factory=list)


def load_selectors(path: Path | str | None = None) -> dict:
    p = Path(path) if path else DEFAULT_SELECTORS_PATH
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    for store in ("amazon", "walmart"):
        if store not in data:
            raise ValueError(f"selectors.yaml is missing the '{store}' section")
    return data


_MONEY = re.compile(r"\$\s*(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)")
_CENTS = re.compile(r"(\d{1,2})\s*¢")


def parse_money(text: str | None) -> Decimal | None:
    """'$4.99' -> 4.99, '$1,234.00' -> 1234.00, '79¢' -> 0.79. None when no amount found."""
    if not text:
        return None
    m = _MONEY.search(text)
    if m:
        try:
            return Decimal(m.group(1).replace(",", ""))
        except InvalidOperation:
            return None
    m = _CENTS.search(text)
    if m:
        return Decimal(m.group(1)) / 100
    return None


_PCT_COUPON = re.compile(r"(\d{1,2}(?:\.\d+)?)\s*%", re.I)
_AMT_COUPON = re.compile(r"\$\s*(\d+(?:\.\d{1,2})?)", re.I)


def parse_coupon(text: str | None) -> tuple[str, Decimal] | None:
    """'Save 15% with coupon' -> ('pct', 0.15); 'Apply $1.00 coupon' -> ('amount', 1.00).

    Only text that mentions a coupon is considered.
    """
    if not text or "coupon" not in text.lower():
        return None
    m = _PCT_COUPON.search(text)
    if m:
        return "pct", (Decimal(m.group(1)) / 100)
    m = _AMT_COUPON.search(text)
    if m:
        return "amount", Decimal(m.group(1))
    return None


_WCASH = re.compile(r"\$\s*(\d+(?:\.\d{1,2})?)\s*(?:in\s+)?walmart\s+cash", re.I)


def parse_walmart_cash(text: str | None) -> Decimal | None:
    """'Earn $0.50 Walmart Cash' -> 0.50."""
    if not text:
        return None
    m = _WCASH.search(text)
    return Decimal(m.group(1)) if m else None


def clean(text: str | None) -> str | None:
    if text is None:
        return None
    t = re.sub(r"\s+", " ", text).strip()
    return t or None
