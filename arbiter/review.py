"""Everything the Review page shows for one run, built from the database (no web code here)."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from arbiter.config import Settings
from arbiter.db.models import Evaluation, IgnoredWarning, Item, Observation, Run
from arbiter.evaluate import FINISHED, amazon_cart_offer, amazon_offer, walmart_offer
from arbiter.pricing.history import is_all_time_low
from arbiter.pricing.net import amazon_net, walmart_net
from arbiter.pricing.tiers import preselected, review_sort_key

UNIT_LABEL = {"oz": "oz", "fl_oz": "fl oz", "count": "ct"}
CROSS_LABEL = {"strong_buy": "Strong Buy", "buy": "Buy", "neutral": "Neutral"}
HIST_LABEL = {"great": "Great price", "typical": "Typical", "high": "High price"}
STORE_LEVEL = ("blocked", "signed out", "skipped")  # shown once in the header, not per item
NOT_ATTENTION = (*STORE_LEVEL, "Walmart status", "out of stock on the Walmart list")  # out of stock is "not available", not a problem


def local(dt: datetime | None) -> datetime | None:
    """Stored times are naive UTC; show them in local time."""
    return None if dt is None else dt.replace(tzinfo=timezone.utc).astimezone().replace(tzinfo=None)


def fmt_duration(start: datetime | None, end: datetime | None) -> str:
    if not start or not end:
        return "-"
    secs = int((end - start).total_seconds())
    return f"{secs // 60}m {secs % 60:02d}s"


def warnings_of(obs: Observation | None) -> list[str]:
    return json.loads(obs.parse_warnings) if obs is not None and obs.parse_warnings else []


@dataclass
class StoreCell:
    checked: bool
    available: bool = False
    net: Decimal | None = None  # after coupons / S&S / Walmart Cash, before cashback
    cart_price: Decimal | None = None  # what one unit adds to the cart subtotal
    size: Decimal | None = None
    unit: str = ""
    unit_cents: Decimal | None = None
    url: str = ""
    notes: list[str] = field(default_factory=list)
    status: str = ""  # "", "not checked", "blocked", "signed out", "not available", "failed"


@dataclass
class Row:
    item: Item
    amazon: StoreCell
    walmart: StoreCell
    winner: str | None
    channel: str | None
    edge: Decimal | None
    cross_tier: str | None
    hist_tier: str | None
    hist_n: int | None
    all_time_low: bool
    approve: bool
    qty: int

    @property
    def sns(self) -> bool:
        return self.winner == "amazon" and self.channel == "sns"

    @property
    def cross_label(self) -> str:
        return CROSS_LABEL.get(self.cross_tier or "", "")

    def hist_label(self, min_obs: int) -> str:
        if self.hist_tier == "building":
            return f"Building history, {self.hist_n}/{min_obs}"
        return HIST_LABEL.get(self.hist_tier or "", "")

    @property
    def sort_key(self):
        return review_sort_key(self.cross_tier, self.hist_tier, self.edge)


@dataclass
class Attention:
    item: Item
    store: str
    message: str


@dataclass
class Review:
    run: Run
    started: datetime | None
    duration: str
    warnings: list[str]
    blocked: list[str]
    signed_out: list[str]
    rows: list[Row]
    sns_picks: list[Row]
    unavailable: list[Row]
    attention: list[Attention]
    ignored: int = 0  # notes hidden because the user ignored them


def latest_run(session: Session) -> Run | None:
    return session.scalars(
        select(Run).where(Run.status.in_(FINISHED)).order_by(Run.started_at.desc(), Run.id.desc()).limit(1)
    ).first()


def product_urls(selectors: dict, item: Item) -> tuple[str, str]:
    return (selectors["amazon"]["product_url"].format(asin=item.amazon_asin),
            selectors["walmart"]["product_url"].format(item_id=item.walmart_item_id))


def _store_status(obs: Observation | None) -> str:
    if obs is None:
        return "not checked"
    if obs.available:
        return ""
    w = warnings_of(obs)
    for s in ("blocked", "signed out"):
        if s in w:
            return s
    if any(x.startswith(("parse failed", "not on the Walmart list", "skipped")) for x in w):
        return "failed"
    return "not available"


def amazon_cell(item: Item, obs: Observation | None, unit_cents: Decimal | None, url: str) -> StoreCell:
    c = StoreCell(obs is not None, bool(obs and obs.available), size=item.amazon_size,
                  unit=UNIT_LABEL[item.size_unit], unit_cents=unit_cents, url=url, status=_store_status(obs))
    net = amazon_net(amazon_offer(obs))
    cart = amazon_net(amazon_cart_offer(obs))
    c.net = net.amount if net else None
    c.cart_price = cart.amount if cart else None
    if obs is not None and obs.available:
        if obs.coupon_type == "pct":
            c.notes.append(f"{(obs.coupon_value * 100).normalize():f}% coupon" + (" (also S&S)" if obs.coupon_applies_to_sns else ""))
        elif obs.coupon_type == "amount":
            c.notes.append(f"${obs.coupon_value:.2f} coupon" + (" (also S&S)" if obs.coupon_applies_to_sns else ""))
        if obs.sns_price is not None:
            c.notes.append(f"S&S ${obs.sns_price:.2f}")
        if net and net.channel == "sns":
            c.notes.append("S&S is cheaper")
    return c


def walmart_cell(item: Item, obs: Observation | None, unit_cents: Decimal | None, url: str) -> StoreCell:
    c = StoreCell(obs is not None, bool(obs and obs.available), size=item.walmart_size,
                  unit=UNIT_LABEL[item.size_unit], unit_cents=unit_cents, url=url, status=_store_status(obs))
    net = walmart_net(walmart_offer(obs))
    c.net = c.cart_price = net.amount if net else None
    if obs is not None and obs.available:
        if obs.walmart_cash:
            c.notes.append(f"${obs.walmart_cash:.2f} Walmart Cash")
        if obs.coupon_type == "pct":
            c.notes.append(f"{(obs.coupon_value * 100).normalize():f}% coupon")
        elif obs.coupon_type == "amount":
            c.notes.append(f"${obs.coupon_value:.2f} coupon")
    return c


def _previous_obs(session: Session, run: Run, item_id: int, store: str) -> Observation | None:
    return session.scalars(
        select(Observation).join(Run, Run.id == Observation.run_id)
        .where(Observation.item_id == item_id, Observation.store == store, Observation.available.is_(True),
               Run.started_at < run.started_at)
        .order_by(Run.started_at.desc()).limit(1)
    ).first()


def _all_past_units(session: Session, run: Run, item_id: int) -> list[Decimal]:
    rows = session.execute(
        select(Evaluation.amazon_effective_unit, Evaluation.walmart_effective_unit)
        .join(Run, Run.id == Evaluation.run_id)
        .where(Evaluation.item_id == item_id, Run.started_at < run.started_at)
    ).all()
    return [u for pair in rows for u in pair if u is not None]


def price_jump(prev: Decimal | None, now: Decimal | None, limit: Decimal) -> Decimal | None:
    """Relative change since the previous run when it exceeds the limit, else None."""
    if prev is None or now is None or prev == 0:
        return None
    change = (now - prev) / prev
    return change if abs(change) > limit else None


def build_review(session: Session, run: Run, settings: Settings, selectors: dict) -> Review:
    evals = {e.item_id: e for e in session.scalars(select(Evaluation).where(Evaluation.run_id == run.id))}
    obs: dict[int, dict[str, Observation]] = {}
    for o in session.scalars(select(Observation).where(Observation.run_id == run.id)):
        obs.setdefault(o.item_id, {})[o.store] = o

    rows: list[Row] = []
    attention: list[Attention] = []
    ignored = ignored_keys(session)
    hidden = 0
    blocked: set[str] = set()
    signed_out: set[str] = set()
    for item_id in sorted(set(evals) | set(obs)):
        item = session.get(Item, item_id)
        ev = evals.get(item_id)
        a_url, w_url = product_urls(selectors, item)
        a_obs, w_obs = obs.get(item_id, {}).get("amazon"), obs.get(item_id, {}).get("walmart")
        a = amazon_cell(item, a_obs, ev.amazon_effective_unit if ev else None, a_url)
        w = walmart_cell(item, w_obs, ev.walmart_effective_unit if ev else None, w_url)
        winner = ev.winner if ev else None
        winner_unit = (ev.amazon_effective_unit if winner == "amazon" else ev.walmart_effective_unit) if winner else None
        row = Row(
            item=item, amazon=a, walmart=w, winner=winner, channel=ev.winner_channel if ev else None,
            edge=ev.edge_pct if ev else None, cross_tier=ev.cross_tier if ev else None,
            hist_tier=ev.hist_tier if ev else None, hist_n=ev.hist_n if ev else None,
            all_time_low=winner_unit is not None and is_all_time_low(winner_unit, _all_past_units(session, run, item_id)),
            approve=False, qty=item.default_qty,
        )
        row.approve = winner is not None and not row.sns and preselected(row.cross_tier, settings.tiers)
        rows.append(row)

        for store, o, cell in (("amazon", a_obs, a), ("walmart", w_obs, w)):
            if cell.status == "blocked":
                blocked.add(store)
            elif cell.status == "signed out":
                signed_out.add(store)
            for msg in warnings_of(o):
                if msg.startswith(NOT_ATTENTION):
                    continue
                if (item_id, store, msg) in ignored:
                    hidden += 1
                else:
                    attention.append(Attention(item, store, msg))
            prev = _previous_obs(session, run, item_id, store) if cell.available else None
            if prev is not None:
                prev_net = (amazon_net(amazon_offer(prev)) if store == "amazon" else walmart_net(walmart_offer(prev)))
                jump = price_jump(prev_net.amount if prev_net else None, cell.net, settings.sanity.max_price_jump)
                if jump is not None:
                    msg = (f"price changed {jump * 100:+.0f}% since the last run "
                           f"(${prev_net.amount:.2f} to ${cell.net:.2f}): check it is the right listing")
                    if (item_id, store, msg) in ignored:
                        hidden += 1
                    else:
                        attention.append(Attention(item, store, msg))

    rows.sort(key=lambda r: r.sort_key)
    return Review(
        run=run,
        started=local(run.started_at),
        duration=fmt_duration(run.started_at, run.finished_at),
        warnings=[w for w in (run.error_summary or "").split("; ") if w],
        blocked=sorted(blocked),
        signed_out=sorted(signed_out),
        rows=[r for r in rows if r.winner is not None],
        sns_picks=[r for r in rows if r.sns],
        unavailable=[r for r in rows if r.winner is None],
        attention=attention,
        ignored=hidden,
    )


def ignored_keys(session: Session, item_id: int | None = None) -> set[tuple[int, str, str]]:
    q = select(IgnoredWarning.item_id, IgnoredWarning.store, IgnoredWarning.message)
    if item_id is not None:
        q = q.where(IgnoredWarning.item_id == item_id)
    return {tuple(r) for r in session.execute(q)}


# ---- live progress ----------------------------------------------------------------

STALE_AFTER = timedelta(minutes=75)  # a run is stopped at 60 minutes; older "running" rows crashed


def current_run(session: Session, now: datetime | None = None) -> Run | None:
    from arbiter.db.models import utcnow
    now = now or utcnow()
    return session.scalars(
        select(Run).where(Run.status == "running", Run.started_at > now - STALE_AFTER)
        .order_by(Run.started_at.desc()).limit(1)
    ).first()


@dataclass
class Progress:
    run_id: int
    store: str | None
    done: int
    total: int


def run_progress(session: Session, run: Run, log_path) -> Progress:
    """Store being read and items done there, from the run log and the saved observations."""
    total, store = 0, None
    try:
        with open(log_path, encoding="utf-8") as f:
            for line in f:
                rec = json.loads(line)
                if rec.get("event") == "run_started":
                    total = len(rec.get("items", []))
                elif rec.get("event") == "store_started":
                    store = rec.get("store")
    except (OSError, ValueError):
        pass
    done = 0
    if store:
        done = len(session.scalars(
            select(Observation.id).where(Observation.run_id == run.id, Observation.store == store)).all())
    return Progress(run.id, store, done, total)


def read_log(log_path) -> list[dict]:
    try:
        with open(log_path, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]
    except (OSError, ValueError):
        return []
