"""Evaluations: the derived result per item (product) per run, computed from that run's observations.

The winner, edge and tiers come from the item's preferred options only. Other sizes are
priced too and may be suggested (spec: Size options): a larger size when it is at least
`suggest_larger_threshold` cheaper per unit than the winner, a smaller (or equal) size when
it is at least `suggest_smaller_threshold` cheaper (default 0: the same or cheaper).

Sizes come from the catalog (the user confirmed them when adding the option); a page whose
size or unit disagrees with the catalog is flagged on the review screen, not used here.
A store with no observation in the run (not checked) counts as unavailable.
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from arbiter.config import Settings
from arbiter.db.models import Evaluation, Observation, Option, Product, Run
from arbiter.pricing.compare import Evaluation as Result
from arbiter.pricing.compare import effective, evaluate, unit_price_cents
from arbiter.pricing.history import PricePoint, historical_tier
from arbiter.pricing.net import AmazonOffer, Coupon, WalmartOffer, amazon_net, walmart_net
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
    return AmazonOffer(True, obs.list_price, obs.sns_price, _coupon(obs), bool(obs.coupon_applies_to_sns),
                       obs.coupon_applies_to_cart is not False)


def amazon_cart_offer(obs: Observation | None) -> AmazonOffer:
    """The one-time (cart) purchase only, ignoring Subscribe & Save."""
    o = amazon_offer(obs)
    return AmazonOffer(o.available, o.list_price, None, o.coupon, False, o.coupon_applies_to_cart)


def walmart_offer(obs: Observation | None) -> WalmartOffer:
    if obs is None or not obs.available:
        return WalmartOffer(False)
    return WalmartOffer(True, obs.list_price, obs.walmart_cash or Decimal(0), _coupon(obs))


def option_size(product: Product, option: Option | None) -> Size:
    """The option's catalog size. With no option, a placeholder of 1 in the product's unit:
    the store is then unavailable, so the size is never used."""
    return Size(option.size if option is not None else Decimal(1), product.size_unit)


def evaluate_preferred(product: Product, amazon: Observation | None, walmart: Observation | None,
                       settings: Settings) -> Result:
    """Winner, edge and cross-store tier from the preferred options' observations."""
    a_opt, w_opt = product.preferred("amazon"), product.preferred("walmart")
    return evaluate(amazon_offer(amazon if a_opt else None), walmart_offer(walmart if w_opt else None),
                    option_size(product, a_opt), option_size(product, w_opt), settings.cashback, settings.tiers)


def cart_unit(option: Option, obs: Observation | None, settings: Settings, unit: str) -> Decimal | None:
    """Effective cents per unit of buying this option in the cart (no Subscribe & Save), or None."""
    if obs is None or not obs.available:
        return None
    if option.store == "amazon":
        net, rate = amazon_net(amazon_cart_offer(obs)), settings.cashback.amazon
    else:
        net, rate = walmart_net(walmart_offer(obs)), settings.cashback.walmart
    if net is None:
        return None
    return unit_price_cents(effective(net.amount, rate), Size(option.size, unit))


def thresholds(product: Product, settings: Settings) -> tuple[Decimal, Decimal]:
    larger = product.suggest_larger_threshold
    smaller = product.suggest_smaller_threshold
    return (settings.sizes.suggest_larger_threshold if larger is None else larger,
            settings.sizes.suggest_smaller_threshold if smaller is None else smaller)


def suggestions(product: Product, winner: Option | None, winner_unit: Decimal | None,
                obs_by_option: dict[int, Observation], settings: Settings
                ) -> tuple[tuple[Option, Decimal] | None, tuple[Option, Decimal] | None]:
    """(larger, smaller) suggestions as (option, discount), or None for each.

    Candidates are the item's active other-size options with a price in this run. The
    cheapest per unit on each side of the winner's size is suggested when its discount
    reaches that side's threshold."""
    if winner is None or winner_unit is None or winner_unit <= 0:
        return None, None
    larger_t, smaller_t = thresholds(product, settings)
    best: dict[bool, tuple[Option, Decimal]] = {}
    for o in product.options:
        if o.role != "other" or not o.active:
            continue
        unit = cart_unit(o, obs_by_option.get(o.id), settings, product.size_unit)
        if unit is None:
            continue
        side = o.size > winner.size
        if side not in best or unit < best[side][1]:
            best[side] = (o, unit)
    out: list[tuple[Option, Decimal] | None] = []
    for side, limit in ((True, larger_t), (False, smaller_t)):
        if side not in best:
            out.append(None)
            continue
        o, unit = best[side]
        discount = Decimal(1) - unit / winner_unit
        out.append((o, discount) if discount >= limit else None)
    return out[0], out[1]


def winner_unit_of(ev: Evaluation) -> Decimal | None:
    """The run's preferred winner's effective unit price (the item's history point for that run)."""
    if ev.winner == "amazon":
        return ev.amazon_effective_unit
    if ev.winner == "walmart":
        return ev.walmart_effective_unit
    return None


def past_points(session: Session, product_id: int, before: datetime) -> list[PricePoint]:
    """This item's history before `before`: each earlier run's preferred winner's effective unit
    price, whichever store won that run (one point per run with a winner)."""
    rows = session.execute(
        select(Run.started_at, Evaluation).join(Run, Run.id == Evaluation.run_id)
        .where(Evaluation.product_id == product_id, Run.started_at < before, Evaluation.winner.is_not(None))
    ).all()
    return [PricePoint(at, u) for at, ev in rows if (u := winner_unit_of(ev)) is not None]


def evaluate_run(session: Session, run_id: int, settings: Settings) -> list[Evaluation]:
    """(Re)compute the evaluations for one run. History uses only earlier runs."""
    run = session.get(Run, run_id)
    if run is None:
        raise LookupError(f"no run with id {run_id}")
    obs_by_option: dict[int, Observation] = {}
    products: dict[int, Product] = {}
    for obs, opt in session.execute(
        select(Observation, Option).join(Option, Option.id == Observation.option_id)
        .where(Observation.run_id == run_id).order_by(Observation.id)
    ):
        obs_by_option.setdefault(obs.option_id, obs)
        products.setdefault(opt.product_id, opt.product)

    session.execute(delete(Evaluation).where(Evaluation.run_id == run_id))
    out: list[Evaluation] = []
    for product_id, product in sorted(products.items()):
        a_opt, w_opt = product.preferred("amazon"), product.preferred("walmart")
        r = evaluate_preferred(product, obs_by_option.get(a_opt.id) if a_opt else None,
                               obs_by_option.get(w_opt.id) if w_opt else None, settings)
        row = Evaluation(
            run_id=run_id, product_id=product_id,
            amazon_option_id=a_opt.id if a_opt else None, walmart_option_id=w_opt.id if w_opt else None,
            amazon_effective_unit=r.amazon_effective_unit, walmart_effective_unit=r.walmart_effective_unit,
            winner=r.winner, winner_channel=r.winner_channel, edge_pct=r.edge_pct, cross_tier=r.cross_tier,
        )
        if r.winner is not None:
            winner_opt = a_opt if r.winner == "amazon" else w_opt
            larger, smaller = suggestions(product, winner_opt, r.winner_unit, obs_by_option, settings)
            if larger:
                row.suggest_larger_option_id, row.suggest_larger_pct = larger[0].id, larger[1]
            if smaller:
                row.suggest_smaller_option_id, row.suggest_smaller_pct = smaller[0].id, smaller[1]
            h = historical_tier(r.winner_unit, past_points(session, product_id, run.started_at),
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
        if only_missing and session.scalar(select(Evaluation.product_id).where(Evaluation.run_id == run.id).limit(1)) is not None:
            continue
        evaluate_run(session, run.id, settings)
        done.append(run.id)
    return done
