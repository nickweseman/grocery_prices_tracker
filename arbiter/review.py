"""Everything the Review page shows for one run, built from the database (no web code here)."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from arbiter.config import Settings
from arbiter.db.models import CartPlan, Evaluation, IgnoredWarning, Observation, Option, Product, Run
from arbiter.evaluate import FINISHED, amazon_cart_offer, amazon_offer, cart_unit, walmart_offer
from arbiter.pricing.history import is_all_time_low
from arbiter.pricing.net import amazon_net, walmart_net
from arbiter.pricing.tiers import preselected, review_sort_key

UNIT_LABEL = {"oz": "oz", "fl_oz": "fl oz", "count": "ct"}
CROSS_LABEL = {"strong_buy": "Strong Buy", "buy": "Buy", "neutral": "Neutral"}
HIST_LABEL = {"great": "Great price", "typical": "Typical", "high": "High price"}
STORE_LEVEL = ("blocked", "signed out", "skipped")  # shown once in the header, not per item
NOT_ATTENTION = (*STORE_LEVEL, "Walmart status", "out of stock on the Walmart list", "S&S estimated")  # out of stock is "not available", not a problem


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
    """One store's preferred option of an item, as read in the run."""

    checked: bool
    option: Option | None = None  # None: the item has no preferred listing at this store
    available: bool = False
    net: Decimal | None = None  # after coupons / S&S / Walmart Cash, before cashback
    cart_price: Decimal | None = None  # what one unit adds to the cart subtotal
    size: Decimal | None = None
    unit: str = ""
    unit_cents: Decimal | None = None
    url: str = ""
    notes: list[str] = field(default_factory=list)
    status: str = ""  # "", "not sold there", "not checked", "blocked", "signed out", "not available", "failed"


@dataclass
class Choice:
    """An option the row can be switched to (any size with a cart price in this run)."""

    option: Option
    cart_price: Decimal  # one unit, after coupons / Walmart Cash
    unit_cents: Decimal  # after cashback, cart purchase
    unit: str

    @property
    def label(self) -> str:
        size = f"{self.option.size.normalize():f} {self.unit}"
        return f"{self.option.store.title()} {size}" + ("" if self.option.role == "preferred" else " (other size)")


@dataclass
class SizeTip:
    """A size suggestion shown on the row (spec: Size options)."""

    choice: Choice
    discount: Decimal  # how much cheaper per unit than the winner
    extra_cost: Decimal | None  # this option's price minus the winner's, at each one's quantity
    larger: bool


@dataclass
class Row:
    item: Product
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
    choices: list[Choice] = field(default_factory=list)
    chosen: int | None = None  # option id selected by default (the preferred winner)
    tips: list[SizeTip] = field(default_factory=list)
    planned: bool = False  # in the run's saved cart plan
    added_qty: int = 0  # already put in the cart by the app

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
    def other_sizes(self) -> list[Choice]:
        """Other sizes with a price today (named when the preferred sizes are not available)."""
        return [c for c in self.choices if c.option.role != "preferred"]

    @property
    def sort_key(self):
        return review_sort_key(self.cross_tier, self.hist_tier, self.edge)


@dataclass
class Attention:
    item: Product
    option: Option
    message: str

    @property
    def store(self) -> str:
        return self.option.store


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
    has_plan: bool = False  # the run has a saved cart plan


def latest_run(session: Session) -> Run | None:
    return session.scalars(
        select(Run).where(Run.status.in_(FINISHED)).order_by(Run.started_at.desc(), Run.id.desc()).limit(1)
    ).first()


def product_url(selectors: dict, option: Option) -> str:
    if option.store == "amazon":
        return selectors["amazon"]["product_url"].format(asin=option.listing_id)
    return selectors["walmart"]["product_url"].format(item_id=option.listing_id)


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


def _no_listing(item: Product) -> StoreCell:
    return StoreCell(True, None, unit=UNIT_LABEL[item.size_unit], status="not sold there")


def amazon_cell(item: Product, option: Option | None, obs: Observation | None, unit_cents: Decimal | None,
                url: str) -> StoreCell:
    if option is None:
        return _no_listing(item)
    c = StoreCell(obs is not None, option, bool(obs and obs.available), size=option.size,
                  unit=UNIT_LABEL[item.size_unit], unit_cents=unit_cents, url=url, status=_store_status(obs))
    net = amazon_net(amazon_offer(obs))
    cart = amazon_net(amazon_cart_offer(obs))
    c.net = net.amount if net else None
    c.cart_price = cart.amount if cart else None
    if obs is not None and obs.available:
        if obs.coupon_type in ("pct", "amount"):
            amt = (f"{(obs.coupon_value * 100).normalize():f}%" if obs.coupon_type == "pct"
                   else f"${obs.coupon_value:.2f}")
            if obs.coupon_applies_to_cart is False:
                c.notes.append(f"{amt} S&S coupon (first subscription order only)")
            else:
                c.notes.append(f"{amt} coupon" + (" (also S&S)" if obs.coupon_applies_to_sns else ""))
        if obs.sns_price is not None:
            est = next((w for w in warnings_of(obs) if w.startswith("S&S estimated")), None)
            c.notes.append(f"S&S ${obs.sns_price:.2f}" + (f" (estimated: {est.split(': ', 1)[1]})" if est else ""))
        if net and net.channel == "sns":
            c.notes.append("S&S is cheaper")
    return c


def walmart_cell(item: Product, option: Option | None, obs: Observation | None, unit_cents: Decimal | None,
                 url: str) -> StoreCell:
    if option is None:
        return _no_listing(item)
    c = StoreCell(obs is not None, option, bool(obs and obs.available), size=option.size,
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


def cart_price(option: Option, obs: Observation | None) -> Decimal | None:
    """One unit's price in the cart (no Subscribe & Save), after coupons and Walmart Cash."""
    if obs is None or not obs.available:
        return None
    net = amazon_net(amazon_cart_offer(obs)) if option.store == "amazon" else walmart_net(walmart_offer(obs))
    return net.amount if net else None


def choices_for(item: Product, obs_by_option: dict[int, Observation], settings: Settings) -> list[Choice]:
    out: list[Choice] = []
    for o in item.options:
        if not o.active:
            continue
        ob = obs_by_option.get(o.id)
        price = cart_price(o, ob)
        unit = cart_unit(o, ob, settings, item.size_unit)
        if price is not None and unit is not None:
            out.append(Choice(o, price, unit, UNIT_LABEL[item.size_unit]))
    return out


def _previous_obs(session: Session, run: Run, option_id: int) -> Observation | None:
    return session.scalars(
        select(Observation).join(Run, Run.id == Observation.run_id)
        .where(Observation.option_id == option_id, Observation.available.is_(True),
               Run.started_at < run.started_at)
        .order_by(Run.started_at.desc()).limit(1)
    ).first()


def all_past_units(session: Session, run: Run, product_id: int) -> list[Decimal]:
    """Every unit price recorded for the item's preferred options at either store before `run`."""
    rows = session.execute(
        select(Evaluation.amazon_effective_unit, Evaluation.walmart_effective_unit)
        .join(Run, Run.id == Evaluation.run_id)
        .where(Evaluation.product_id == product_id, Run.started_at < run.started_at)
    ).all()
    return [u for pair in rows for u in pair if u is not None]


def price_jump(prev: Decimal | None, now: Decimal | None, limit: Decimal) -> Decimal | None:
    """Relative change since the previous run when it exceeds the limit, else None."""
    if prev is None or now is None or prev == 0:
        return None
    change = (now - prev) / prev
    return change if abs(change) > limit else None


def _net_of(option: Option, obs: Observation | None) -> Decimal | None:
    net = amazon_net(amazon_offer(obs)) if option.store == "amazon" else walmart_net(walmart_offer(obs))
    return net.amount if net else None


def build_review(session: Session, run: Run, settings: Settings, selectors: dict) -> Review:
    evals = {e.product_id: e for e in session.scalars(select(Evaluation).where(Evaluation.run_id == run.id))}
    obs_by_option: dict[int, Observation] = {}
    products: dict[int, Product] = {}
    for o, opt in session.execute(
        select(Observation, Option).join(Option, Option.id == Observation.option_id)
        .where(Observation.run_id == run.id).order_by(Observation.id)
    ):
        obs_by_option.setdefault(o.option_id, o)
        products.setdefault(opt.product_id, opt.product)
    for pid in evals:
        if pid not in products:
            products[pid] = session.get(Product, pid)

    rows: list[Row] = []
    attention: list[Attention] = []
    ignored = ignored_keys(session)
    hidden = 0
    blocked: set[str] = set()
    signed_out: set[str] = set()
    for pid in sorted(products):
        item = products[pid]
        ev = evals.get(pid)
        a_opt, w_opt = item.preferred("amazon"), item.preferred("walmart")
        a_obs = obs_by_option.get(a_opt.id) if a_opt else None
        w_obs = obs_by_option.get(w_opt.id) if w_opt else None
        a = amazon_cell(item, a_opt, a_obs, ev.amazon_effective_unit if ev else None,
                        product_url(selectors, a_opt) if a_opt else "")
        w = walmart_cell(item, w_opt, w_obs, ev.walmart_effective_unit if ev else None,
                         product_url(selectors, w_opt) if w_opt else "")
        winner = ev.winner if ev else None
        winner_opt = (a_opt if winner == "amazon" else w_opt) if winner else None
        winner_unit = (ev.amazon_effective_unit if winner == "amazon" else ev.walmart_effective_unit) if winner else None
        choices = choices_for(item, obs_by_option, settings)
        row = Row(
            item=item, amazon=a, walmart=w, winner=winner, channel=ev.winner_channel if ev else None,
            edge=ev.edge_pct if ev else None, cross_tier=ev.cross_tier if ev else None,
            hist_tier=ev.hist_tier if ev else None, hist_n=ev.hist_n if ev else None,
            all_time_low=winner_unit is not None and is_all_time_low(winner_unit, all_past_units(session, run, pid)),
            approve=False, qty=winner_opt.qty if winner_opt else 1, choices=choices,
            chosen=winner_opt.id if winner_opt else None,
        )
        row.approve = winner is not None and not row.sns and preselected(row.cross_tier, settings.tiers)
        if ev is not None and winner_opt is not None:
            by_id = {c.option.id: c for c in choices}
            winner_price = by_id[winner_opt.id].cart_price if winner_opt.id in by_id else None
            for oid, pct_, larger in ((ev.suggest_larger_option_id, ev.suggest_larger_pct, True),
                                      (ev.suggest_smaller_option_id, ev.suggest_smaller_pct, False)):
                if oid is not None and oid in by_id:
                    c = by_id[oid]
                    extra = (c.cart_price * c.option.qty - winner_price * winner_opt.qty) if winner_price is not None else None
                    row.tips.append(SizeTip(c, pct_, extra, larger))
        rows.append(row)

        for cell in (a, w):
            if cell.status == "blocked":
                blocked.add(cell.option.store)
            elif cell.status == "signed out":
                signed_out.add(cell.option.store)
        for opt in item.options:
            o = obs_by_option.get(opt.id)
            if o is None:
                continue
            for msg in warnings_of(o):
                if msg.startswith(NOT_ATTENTION):
                    continue
                if (opt.id, msg) in ignored:
                    hidden += 1
                else:
                    attention.append(Attention(item, opt, msg))
            prev = _previous_obs(session, run, opt.id) if o.available else None
            if prev is not None:
                prev_net, now_net = _net_of(opt, prev), _net_of(opt, o)
                jump = price_jump(prev_net, now_net, settings.sanity.max_price_jump)
                if jump is not None:
                    msg = (f"price changed {jump * 100:+.0f}% since the last run "
                           f"(${prev_net:.2f} to ${now_net:.2f}): check it is the right listing")
                    if (opt.id, msg) in ignored:
                        hidden += 1
                    else:
                        attention.append(Attention(item, opt, msg))

    # A saved cart plan (Phase 4) replaces the default ticks, sizes and quantities.
    plan = {opt.product_id: cp for cp, opt in session.execute(
        select(CartPlan, Option).join(Option, Option.id == CartPlan.option_id).where(CartPlan.run_id == run.id))}
    for row in rows:
        cp = plan.get(row.item.id)
        row.approve = cp is not None if plan else row.approve
        if cp is not None:
            row.planned, row.chosen, row.qty, row.added_qty = True, cp.option_id, cp.qty, cp.added_qty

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
        has_plan=bool(plan),
    )


def ignored_keys(session: Session, product_id: int | None = None) -> set[tuple[int, str]]:
    """(option_id, message) of every ignored note, or of one item's options."""
    q = select(IgnoredWarning.option_id, IgnoredWarning.message)
    if product_id is not None:
        q = q.join(Option, Option.id == IgnoredWarning.option_id).where(Option.product_id == product_id)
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
    """Store being read and listings done there, from the run log and the saved observations."""
    total, store = 0, None
    try:
        with open(log_path, encoding="utf-8") as f:
            for line in f:
                rec = json.loads(line)
                if rec.get("event") == "run_started":
                    total = len(rec.get("items", []))
                elif rec.get("event") == "store_started":
                    store = rec.get("store")
                    total = rec.get("total", total)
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
