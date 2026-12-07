"""Pre-fill for the Items page Add form: read a new item's Amazon product page once.

Walmart is not read: its bot check blocks the automated browser, so the user types the
Walmart size. The next run checks it against the Walmart List.
"""
from __future__ import annotations

import random
from dataclasses import asdict, dataclass, field
from types import SimpleNamespace

from arbiter.config import Settings
from arbiter.pricing.units import UnitError, parse_size_text
from arbiter.stores.base import Blocked, Offer, SignedOut


@dataclass
class StoreFetch:
    ok: bool = False
    error: str | None = None
    title: str | None = None
    available: bool | None = None
    list_price: str | None = None
    sns_price: str | None = None
    coupon: str | None = None
    walmart_cash: str | None = None
    raw_size_text: str | None = None
    size: str | None = None  # parsed, in base units
    unit: str | None = None
    warnings: list[str] = field(default_factory=list)


@dataclass
class FetchResult:
    amazon_asin: str
    walmart_item_id: str
    amazon: StoreFetch

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "FetchResult":
        return cls(d["amazon_asin"], d["walmart_item_id"], StoreFetch(**d["amazon"]))


def from_offer(offer: Offer) -> StoreFetch:
    f = StoreFetch(ok=True, title=offer.title, available=offer.available, raw_size_text=offer.raw_size_text,
                   warnings=list(offer.warnings))
    money = lambda v: None if v is None else str(v)  # noqa: E731
    f.list_price, f.sns_price, f.walmart_cash = money(offer.list_price), money(offer.sns_price), money(offer.walmart_cash)
    if offer.coupon_type == "pct":
        f.coupon = f"{(offer.coupon_value * 100).normalize():f}% off"
    elif offer.coupon_type == "amount":
        f.coupon = f"${offer.coupon_value:.2f} off"
    for text in (offer.raw_size_text, offer.title):
        if not text:
            continue
        try:
            s = parse_size_text(text)
        except UnitError:
            continue
        f.size, f.unit = str(s.value.normalize()), s.unit
        break
    else:
        f.warnings.append("size not found on the page: enter it by hand")
    return f


def _error(e: Exception) -> StoreFetch:
    if isinstance(e, Blocked):
        return StoreFetch(error="blocked by a bot check (not solved automatically)")
    if isinstance(e, SignedOut):
        return StoreFetch(error="signed out: run `arbiter login`")
    return StoreFetch(error=f"{type(e).__name__}: {e}"[:300])


def fetch_with_page(page, settings: Settings, selectors: dict, asin: str, walmart_id: str,
                    rng: random.Random | None = None) -> FetchResult:
    """Read the Amazon page only. The Walmart ID is passed through to pre-fill the form."""
    from arbiter.stores.amazon import AmazonAdapter

    try:
        offer = AmazonAdapter(page, selectors["amazon"], rng).get_offer(SimpleNamespace(amazon_asin=asin))
        amazon = from_offer(offer)
    except Exception as e:
        amazon = _error(e)
    return FetchResult(asin, walmart_id, amazon)


def fetch_item(settings: Settings, selectors: dict, asin: str, walmart_id: str) -> FetchResult:
    """Open the browser profile and read the Amazon page once. Caller holds the RunLock."""
    from arbiter.browser.profile import open_profile

    with open_profile(settings.browser) as ctx:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        return fetch_with_page(page, settings, selectors, asin, walmart_id)
