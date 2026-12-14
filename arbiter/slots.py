"""Amazon same-day grocery delivery slots over the day (approved 2026-12-12).

Amazon releases the day's same-day grocery slots overnight (about 8-10 PM) or early morning (6 AM
or earlier). While they last, prices and orders are normal. Some time between about 10 AM and 2 PM
they run out: Amazon then charges for delivery ("$4.99 delivery in 3 hours") or the product page,
still showing the price and "In Stock", says the item cannot be shipped (seen 2026-12-12 10:50).
Prices read then cannot be ordered, so there is no point in a run.

The timed check loads ONE tracked grocery product page at the times in `slots.times` and records
what it says; each Amazon list export records what it shows too. A bot check ends that check: it
is recorded, never worked around, and the next timed check tries again (changed 2026-12-12: a
check an hour after a bot check loaded normally).
"""
from __future__ import annotations

import random
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from arbiter.config import Settings
from arbiter.db.models import Option, Product, SlotCheck, utcnow
from arbiter.stores.amazon_file import delivery_charge
from arbiter.stores.base import Blocked, SignedOut
from arbiter.stores.page_utils import first_text
from arbiter.stores.walmart_list import ListRead

OPEN, FEE, FULL, UNKNOWN, BLOCKED, SIGNED_OUT, ERROR = "open", "fee", "full", "unknown", "blocked", "signed_out", "error"
EXPRESS = "express"  # Amazon's 30-minute delivery ("Arrives in 18 minutes"): a separate service, not the slots
OPEN_NEXT = "open_next_day"  # free delivery, but the first slot is tomorrow: today's are gone
STATE_LABELS = {OPEN: "Open", OPEN_NEXT: "Free (next day)", FEE: "Delivery fee", FULL: "Full",
                EXPRESS: "30-min delivery", UNKNOWN: "Unclear", BLOCKED: "Bot check", SIGNED_OUT: "Signed out",
                ERROR: "Failed"}
SLOT_STATES = (OPEN, OPEN_NEXT, FEE, FULL)  # what the slots themselves can be
_FEE = re.compile(r"\$\s*(\d+(?:\.\d{1,2})?)\s*delivery", re.I)
_EXPRESS = re.compile(r"arrives in \d+\s*(?:minutes?|mins?)\b", re.I)
STORE_WIDE_PREFIX = "Amazon list showed a delivery charge on"
DELIVERY_PREFIX = "Amazon list shows $"


def classify_delivery(text: str | None, undeliverable: list[str]) -> str:
    """The state a product page's delivery message shows."""
    if not text:
        return UNKNOWN
    t = text.lower()
    if any(p in t for p in undeliverable):
        return FULL
    if _EXPRESS.search(text):
        return EXPRESS
    if delivery_charge(text) is not None:
        return FEE
    if "tomorrow" in t:
        return OPEN_NEXT
    return OPEN


# Perishable grocery categories that ship only through same-day grocery slots (leaving out Pantry,
# Beverages and Bakery, where items can ship by regular Prime even when grocery slots are full).
GROCERY_CATEGORIES = ("Produce", "Dairy", "Deli", "Frozen")


def probe_candidates(session: Session) -> list[Option]:
    """Active Amazon listings eligible for the round-robin slot check: perishable grocery
    categories (`GROCERY_CATEGORIES`), or all active Amazon listings if the catalog has none."""
    q = (select(Option).join(Product, Product.id == Option.product_id)
         .where(Option.store == "amazon", Option.active.is_(True), Product.active.is_(True))
         .order_by(Product.id, Option.id))
    grocery = list(session.scalars(q.where(Product.category.in_(GROCERY_CATEGORIES))))
    return grocery or list(session.scalars(q))


def probe_option(session: Session, settings: Settings) -> Option | None:
    """The listing the timed check loads: `slots.probe_asin` if pinned, else round-robin through
    active Amazon grocery listings (`GROCERY_CATEGORIES`), skipping any that have returned
    30-minute delivery (`EXPRESS`) unless every candidate has."""
    if settings.slots.probe_asin:
        return session.scalars(select(Option).where(Option.store == "amazon",
                                                    Option.listing_id == settings.slots.probe_asin)).first()
    candidates = probe_candidates(session)
    if not candidates:
        return None
    asins = [o.listing_id for o in candidates]
    last_asin = session.scalars(
        select(SlotCheck.asin)
        .where(SlotCheck.source == "check", SlotCheck.asin.in_(asins))
        .order_by(SlotCheck.id.desc())
        .limit(1)
    ).first()
    start = (asins.index(last_asin) + 1) % len(candidates) if last_asin is not None else 0
    ordered = candidates[start:] + candidates[:start]
    express_asins = set(session.scalars(
        select(SlotCheck.asin)
        .where(SlotCheck.source == "check", SlotCheck.state == EXPRESS, SlotCheck.asin.is_not(None))
        .distinct()
    ))
    return next((o for o in ordered if o.listing_id not in express_asins), ordered[0])


@dataclass
class CheckResult:
    check: SlotCheck | None
    skipped: str | None = None


def check_slots(session: Session, settings: Settings, selectors: dict, data_dir: Path, *,
                open_browser=None, load_page=None, rng: random.Random | None = None) -> CheckResult:
    """Load one product page and record the slot state. Caller holds the RunLock."""
    if open_browser is None:
        from arbiter.browser.profile import open_profile as open_browser
    if load_page is None:
        from arbiter.stores.common import load_product_page as load_page
    from arbiter.review import product_url
    from arbiter.stores.common import check_page

    option = probe_option(session, settings)
    if option is None:
        return CheckResult(None, "no Amazon listing to check")
    sel = selectors["amazon"]
    url = product_url(selectors, option)
    detail = None
    with open_browser(settings.browser) as ctx:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            load_page(page, url, sel, rng or random.Random())
            check_page(page, sel)
            detail = first_text(page, sel.get("delivery_block", []))
            state = classify_delivery(detail, sel.get("undeliverable_text", []))
        except Blocked as e:
            state, detail = BLOCKED, str(e)
        except SignedOut as e:
            state, detail = SIGNED_OUT, str(e)
        except Exception as e:  # a failed check is recorded; the next one tries again
            state, detail = ERROR, f"{type(e).__name__}: {e}"
        _save_page(page, data_dir, state, option.listing_id)
    check = SlotCheck(source="check", state=state, asin=option.listing_id, detail=(detail or "")[:500] or None)
    session.add(check)
    session.commit()
    return CheckResult(check)


def _save_page(page, data_dir: Path, state: str, asin: str | None = None) -> None:
    """The page as seen, for checking the classification: data/debug/slots/<date>/ (kept 14 days)."""
    try:
        now = datetime.now()
        folder = Path(data_dir) / "debug" / "slots" / f"{now:%Y%m%d}"
        folder.mkdir(parents=True, exist_ok=True)
        name = f"{now:%H%M}-{asin}-{state}.html" if asin else f"{now:%H%M}-{state}.html"
        (folder / name).write_text(page.content(), encoding="utf-8")
    except Exception:
        pass


def export_state(read: ListRead) -> tuple[str, str]:
    """What an Amazon list export says about the slots, and why.

    A store-wide delivery charge is the fee tier. Grocery items showing a delivery charge of their
    own (2026-12-11: the berries fell back to a Whole Foods offer with "$9.95 delivery") mean their
    usual offer cannot be delivered: the slots are full, unless other items show a free delivery
    window (2026-12-13 08:05: 39 items "Overnight 7 AM - 10 AM" while 5 berries still showed
    "$9.95 delivery"): then the slots are open and only those items are charged. Otherwise they look
    open, though the list can still show a normal price for an item its product page says cannot be
    shipped."""
    total = len(read.offers)
    if any(w.startswith(STORE_WIDE_PREFIX) for w in read.warnings):
        return FEE, next(w for w in read.warnings if w.startswith(STORE_WIDE_PREFIX))
    charged = sum(any(w.startswith(DELIVERY_PREFIX) for w in o.warnings) for o in read.offers.values())
    free = {asin: classify_delivery(text, []) for asin, text in read.delivery.items()
            if delivery_charge(text) is None}
    free = {asin: s for asin, s in free.items() if s in (OPEN, OPEN_NEXT)}
    if free:
        state = OPEN if OPEN in free.values() else OPEN_NEXT
        example = next(read.delivery[a] for a, s in free.items() if s == state)
        detail = f"{len(free)} of {total} items show a free delivery window ({example[:60]})"
        if charged:
            detail += f"; {charged} show a delivery charge of their own"
        return state, detail
    if charged:
        return FULL, f"{charged} of {total} items show a delivery charge of their own"
    return OPEN, f"no delivery charges on {total} items"


def record_export(session: Session, read: ListRead) -> SlotCheck:
    state, detail = export_state(read)
    check = SlotCheck(source="export", state=state, detail=detail)
    session.add(check)
    if state in (FEE, FULL):
        read.warnings.append(f"Amazon same-day slots looked {STATE_LABELS[state].lower()} when this list was "
                             f"exported ({detail}): prices may not be orderable until slots open again")
    return check


def timeline(session: Session, days: int = 14, now: datetime | None = None) -> list[SlotCheck]:
    since = (now or utcnow()) - timedelta(days=days)
    return list(session.scalars(select(SlotCheck).where(SlotCheck.checked_at >= since)
                                .order_by(SlotCheck.checked_at)))


STATE_BADGE = {OPEN: "b-strong_buy", OPEN_NEXT: "b-buy", FEE: "b-low", FULL: "b-high", EXPRESS: "b-sns", UNKNOWN: "b-neutral", BLOCKED: "b-off",
               SIGNED_OUT: "b-off", ERROR: "b-off"}


@dataclass
class Mark:
    at: datetime  # local time
    state: str
    source: str
    detail: str | None
    asin: str | None = None
    item_name: str | None = None

    @property
    def label(self) -> str:
        return STATE_LABELS.get(self.state, self.state)

    @property
    def badge(self) -> str:
        return STATE_BADGE.get(self.state, "b-neutral")

    @property
    def tooltip(self) -> str:
        who = f"{self.item_name} ({self.asin})" if self.item_name and self.asin else (self.asin or "")
        if who and self.detail:
            return f"{who}: {self.detail}"
        return who or self.detail or ""


def by_day(checks: list[SlotCheck], names: dict[str, str] | None = None) -> list[tuple[date, list[Mark]]]:
    """The checks grouped by local date, newest day first, each day in time order."""
    from arbiter.review import local

    lookup = names or {}
    days: dict[date, list[Mark]] = {}
    for c in checks:
        t = local(c.checked_at)
        days.setdefault(t.date(), []).append(
            Mark(t, c.state, c.source, c.detail, c.asin, lookup.get(c.asin) if c.asin else None)
        )
    return sorted(days.items(), reverse=True)


def by_hour(checks: list[SlotCheck]) -> list[tuple[int, dict[str, int]]]:
    """For each local hour that had a check: how often each slot state was seen then (30-minute
    delivery, bot checks, sign-in pages and failures left out). Shows when slots usually open and run out."""
    from arbiter.review import local

    hours: dict[int, dict[str, int]] = {}
    for c in checks:
        if c.state in SLOT_STATES:
            counts = hours.setdefault(local(c.checked_at).hour, {s: 0 for s in SLOT_STATES})
            counts[c.state] += 1
    return sorted(hours.items())


def previous_slot_state(session: Session, before: SlotCheck) -> str | None:
    """The slot state of the last timed check before `before` that saw the slots (bot checks,
    failures and 30-minute delivery skipped)."""
    return session.scalars(select(SlotCheck.state).where(
        SlotCheck.source == "check", SlotCheck.state.in_(SLOT_STATES), SlotCheck.id < before.id)
        .order_by(SlotCheck.id.desc()).limit(1)).first()


def toast_text(check: SlotCheck, previous: str | None) -> tuple[str, str] | None:
    """The toast for a timed check, only when the slot state changed since the last one."""
    if check.state not in SLOT_STATES or check.state == previous:
        return None
    detail = check.detail or ""
    if check.state == OPEN:
        return "Free slots available", "Amazon same-day delivery is free now: a good time to export your Amazon List."
    if check.state == OPEN_NEXT:
        return "Free slots available (next day)", f"Today's slots are gone; free delivery tomorrow. {detail[:120]}"
    if check.state == FEE:
        m = _FEE.search(detail)
        fee = f"${float(m.group(1)):.2f}" if m else "Paid"
        return f"{fee} slots only", f"Free same-day slots are gone. {detail[:120]}"
    return "No slots available", "Amazon cannot deliver grocery items now; prices read now cannot be ordered."
