"""Evaluations: the derived result per item per run, computed from that run's observations.

Sizes come from the catalog (the user confirmed them when adding the item); a page whose
size or unit disagrees with the catalog is flagged on the review screen, not used here.
A store with no observation in the run (not checked) counts as unavailable.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from decimal import Decimal

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from arbiter.config import Settings
from arbiter.db.models import Evaluation, Item, Observation, Run
from arbiter.pricing.compare import Evaluation as Result
from arbiter.pricing.compare import evaluate
from arbiter.pricing.history import PricePoint, historical_tier
from arbiter.pricing.net import AmazonOffer, Coupon, WalmartOffer
from arbiter.pricing.units import Size

FINISHED = ("completed", "partial", "timed_out")


def _coupon(obs: Observation) -> Coupon | None:
    if obs.coupon_type in ("pct", "amount") and obs.coupon_value is not None:
        try:
            return Coupon(obs.coupon_type, obs.coupon_value)
        except ValueError:
            return None
    return None


def amazon_offer(obs: Observation | None) -> AmazonOffer:
    if obs is None or not obs.available:
        return AmazonOffer(False)
    return AmazonOffer(True, obs.list_price, obs.sns_price, _coupon(obs), bool(obs.coupon_applies_to_sns))


def amazon_cart_offer(obs: Observation | None) -> AmazonOffer:
    """The one-time (cart) purchase only, ignoring Subscribe & Save."""
    o = amazon_offer(obs)
    return AmazonOffer(o.available, o.list_price, None, o.coupon, False)


def walmart_offer(obs: Observation | None) -> WalmartOffer:
    if obs is None or not obs.available:
        return WalmartOffer(False)
    return WalmartOffer(True, obs.list_price, obs.walmart_cash or Decimal(0), _coupon(obs))


def sizes(item: Item) -> tuple[Size, Size]:
    return Size(item.amazon_size, item.size_unit), Size(item.walmart_size, item.size_unit)


def evaluate_item(item: Item, amazon: Observation | None, walmart: Observation | None, settings: Settings) -> Result:
    a_size, w_size = sizes(item)
    return evaluate(amazon_offer(amazon), walmart_offer(walmart), a_size, w_size, settings.cashback, settings.tiers)


def past_points(session: Session, item_id: int, store: str, before: datetime) -> list[PricePoint]:
    """This item's effective unit price at one store in every earlier run where it was available."""
    col = Evaluation.amazon_effective_unit if store == "amazon" else Evaluation.walmart_effective_unit
    rows = session.execute(
        select(Run.started_at, col).join(Run, Run.id == Evaluation.run_id)
        .where(Evaluation.item_id == item_id, Run.started_at < before, col.is_not(None))
    ).all()
    return [PricePoint(at, unit) for at, unit in rows]


def evaluate_run(session: Session, run_id: int, settings: Settings) -> list[Evaluation]:
    """(Re)compute the evaluations for one run. History uses only earlier runs."""
    run = session.get(Run, run_id)
    if run is None:
        raise LookupError(f"no run with id {run_id}")
    by_item: dict[int, dict[str, Observation]] = defaultdict(dict)
    for obs in session.scalars(select(Observation).where(Observation.run_id == run_id).order_by(Observation.id)):
        by_item[obs.item_id][obs.store] = obs

    session.execute(delete(Evaluation).where(Evaluation.run_id == run_id))
    out: list[Evaluation] = []
    for item_id, obs in sorted(by_item.items()):
        item = session.get(Item, item_id)
        r = evaluate_item(item, obs.get("amazon"), obs.get("walmart"), settings)
        row = Evaluation(
            run_id=run_id, item_id=item_id,
            amazon_effective_unit=r.amazon_effective_unit, walmart_effective_unit=r.walmart_effective_unit,
            winner=r.winner, winner_channel=r.winner_channel, edge_pct=r.edge_pct, cross_tier=r.cross_tier,
        )
        if r.winner is not None:
            h = historical_tier(r.winner_unit, past_points(session, item_id, r.winner, run.started_at),
                                run.started_at, settings.history)
            row.hist_tier, row.hist_percentile, row.hist_n = h.tier, h.percentile, h.n
        session.add(row)
        out.append(row)
    session.commit()
    return out


def evaluate_runs(session: Session, settings: Settings, only_missing: bool = True) -> list[int]:
    """Evaluate every finished run, oldest first so each run's history is already in place."""
    runs = session.scalars(select(Run).where(Run.status.in_(FINISHED)).order_by(Run.started_at, Run.id)).all()
    done: list[int] = []
    for run in runs:
        if only_missing and session.scalar(select(Evaluation.item_id).where(Evaluation.run_id == run.id).limit(1)) is not None:
            continue
        evaluate_run(session, run.id, settings)
        done.append(run.id)
    return done
