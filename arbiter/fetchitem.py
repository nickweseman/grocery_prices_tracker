"""Pre-fill for the Items page Add form: read a new item once at each store.

Amazon: the product page. Walmart: the user's Walmart List page (the same single page the
daily run reads), so the item must be added to that list on walmart.com first. Walmart
product pages are not opened: Walmart's bot check blocks them.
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
    walmart: StoreFetch

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "FetchResult":
        return cls(d["amazon_asin"], d["walmart_item_id"], StoreFetch(**d["amazon"]), StoreFetch(**d["walmart"]))

    # ---- what the Add form pre-fills -------------------------------------------------
    @property
    def name(self) -> str:
        return self.walmart.title or self.amazon.title or ""

    @property
    def size_unit(self) -> str | None:
        units = {u for u in (self.amazon.unit, self.walmart.unit) if u}
        return units.pop() if len(units) == 1 else None

    @property
    def unit_conflict(self) -> bool:
        return bool(self.amazon.unit and self.walmart.unit and self.amazon.unit != self.walmart.unit)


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
    from arbiter.stores.amazon import AmazonAdapter
    from arbiter.stores.walmart_list import WalmartListAdapter

    rng = rng or random.Random()
    # Walmart first, as in a run: its bot check is the strictest.
    if not settings.walmart.list_url:
        walmart = StoreFetch(error="no Walmart list set (walmart.list_url in config.yaml)")
    else:
        try:
            read = WalmartListAdapter(page, selectors["walmart"], settings.walmart.list_url, rng).read_list()
            offer = read.offers.get(walmart_id)
            walmart = from_offer(offer) if offer else StoreFetch(
                error="not on your Walmart list: add it to the list on walmart.com, then fetch again")
        except Exception as e:
            walmart = _error(e)
        page.wait_for_timeout(rng.uniform(*settings.browser.page_delay_sec) * 1000)
    try:
        offer = AmazonAdapter(page, selectors["amazon"], rng).get_offer(SimpleNamespace(amazon_asin=asin))
        amazon = from_offer(offer)
    except Exception as e:
        amazon = _error(e)
    return FetchResult(asin, walmart_id, amazon, walmart)


def fetch_item(settings: Settings, selectors: dict, asin: str, walmart_id: str) -> FetchResult:
    """Open the browser profile and read both stores once. Caller holds the RunLock."""
    from arbiter.browser.profile import open_profile

    with open_profile(settings.browser) as ctx:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        return fetch_with_page(page, settings, selectors, asin, walmart_id)

