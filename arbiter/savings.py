"""Estimated savings against the user's old habit of buying everything at Walmart.

An item counts once it is added to the Amazon cart (a cart_plans row with added_ok),
and is assumed to have been bought. For each one:

    saved = (Walmart ¢/unit − Amazon cart ¢/unit) × Amazon size × quantity

Walmart is the item's preferred Walmart option; Amazon is the option that went in the cart
(any size of the item).

(computed from the full prices, so it is exact to the cent)

using that run's prices after coupons, Walmart Cash and card cashback. Amazon is the
one-time cart price (Subscribe & Save picks are not added to the cart). The result is
negative when Amazon cost more (a filler move or a manual override). It is $0, with a
note, when Walmart had no price that day or the item is not sold at Walmart. Items added to
the Walmart cart are the baseline itself and save nothing.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from arbiter.config import Settings
from arbiter.db.models import CartPlan, Observation, Option, Run
from arbiter.evaluate import amazon_cart_offer, option_size, walmart_offer
from arbiter.pricing.compare import effective, evaluate
from arbiter.review import local

CENT = Decimal("0.01")


@dataclass
class ItemSaving:
    item_id: int
    name: str
    qty: int
    amazon_unit: Decimal | None  # cents per base unit, Amazon cart price
    walmart_unit: Decimal | None
    saved: Decimal  # dollars
    note: str | None = None


@dataclass
class RunSavings:
    run: Run
    items: list[ItemSaving] = field(default_factory=list)

    @property
    def total(self) -> Decimal:
        return sum((i.saved for i in self.items), Decimal(0))


@dataclass
class Month:
    label: str  # e.g. "December 2026"
    runs: int
    items: int
    saved: Decimal


@dataclass
class SavingsHistory:
    runs: list[RunSavings]  # newest first, only runs with Amazon cart items
    months: list[Month]  # newest first

    @property
    def total(self) -> Decimal:
        return sum((r.total for r in self.runs), Decimal(0))


def item_saving(amazon_option: Option, amazon: Observation | None, walmart_option: Option | None,
                walmart: Observation | None, qty: int, settings: Settings) -> ItemSaving:
    item = amazon_option.product
    ev = evaluate(amazon_cart_offer(amazon), walmart_offer(walmart if walmart_option else None),
                  option_size(item, amazon_option), option_size(item, walmart_option),
                  settings.cashback, settings.tiers)
    a, w = ev.amazon_effective_unit, ev.walmart_effective_unit
    note = None
    if walmart_option is None:
        saved, note = Decimal(0), "not sold at Walmart"
    elif ev.status == "unit_mismatch":
        saved, note = Decimal(0), "units do not compare"
    elif a is None:
        saved, note = Decimal(0), "no Amazon price in this run"
    elif w is None:
        saved, note = Decimal(0), "no Walmart price that day"
    else:
        # From the full prices, not the rounded per-unit ones: Walmart's price scaled to the
        # Amazon size, minus Amazon's price, both after cashback.
        amazon_paid = effective(ev.amazon_net.amount, settings.cashback.amazon)
        walmart_same_size = (effective(ev.walmart_net.amount, settings.cashback.walmart)
                             * amazon_option.size / walmart_option.size)
        saved = ((walmart_same_size - amazon_paid) * qty).quantize(CENT, ROUND_HALF_UP)
    return ItemSaving(item.id, item.name, qty, a, w, saved, note)


def run_savings(session: Session, run: Run, settings: Settings) -> RunSavings:
    plans = session.scalars(
        select(CartPlan).where(CartPlan.run_id == run.id, CartPlan.store == "amazon", CartPlan.added_ok.is_(True))
        .order_by(CartPlan.option_id)
    ).all()
    out = RunSavings(run)
    if not plans:
        return out
    obs: dict[int, Observation] = {}
    for o in session.scalars(select(Observation).where(Observation.run_id == run.id).order_by(Observation.id)):
        obs.setdefault(o.option_id, o)
    for p in plans:
        a_opt = session.get(Option, p.option_id)
        w_opt = a_opt.product.preferred("walmart")
        # What the app put in the cart (a raised quantity not yet added does not count).
        qty = p.added_qty or p.qty
        out.items.append(item_saving(a_opt, obs.get(a_opt.id), w_opt, obs.get(w_opt.id) if w_opt else None,
                                     qty, settings))
    return out


def run_totals(session: Session, settings: Settings) -> dict[int, Decimal]:
    """Saved per run id, for runs with Amazon cart items."""
    return {r.run.id: r.total for r in savings_history(session, settings).runs}


def savings_history(session: Session, settings: Settings) -> SavingsHistory:
    run_ids = session.scalars(
        select(CartPlan.run_id).where(CartPlan.store == "amazon", CartPlan.added_ok.is_(True)).distinct()
    ).all()
    runs = sorted((session.get(Run, i) for i in run_ids), key=lambda r: (r.started_at, r.id), reverse=True)
    per_run = [run_savings(session, r, settings) for r in runs]

    months: dict[tuple[int, int], list[RunSavings]] = defaultdict(list)
    for rs in per_run:
        t = local(rs.run.started_at)
        months[(t.year, t.month)].append(rs)
    month_rows = [
        Month(datetime(y, m, 1).strftime("%B %Y"), len(rs), sum(len(r.items) for r in rs),
              sum((r.total for r in rs), Decimal(0)))
        for (y, m), rs in sorted(months.items(), reverse=True)
    ]
    return SavingsHistory(per_run, month_rows)
