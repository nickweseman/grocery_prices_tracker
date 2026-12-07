"""Steps 2-4: card cashback, unit price, winner and edge, plus the per-item evaluation."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from arbiter.config import Cashback, Tiers
from arbiter.pricing.net import (
    AmazonOffer,
    Channel,
    NetPrice,
    WalmartOffer,
    amazon_net,
    walmart_net,
)
from arbiter.pricing.tiers import CrossTier, cross_store_tier
from arbiter.pricing.units import Size, unit_mismatch

Store = Literal["amazon", "walmart"]
Status = Literal["compared", "only_option", "unavailable", "unit_mismatch"]

UNIT_PLACES = Decimal("0.0001")  # unit prices kept to 4 decimal places of a cent
DISPLAY_PLACES = Decimal("0.01")


def effective(net: Decimal, cashback_rate: Decimal) -> Decimal:
    """Price after card cashback: (1 − rate) × net."""
    return (Decimal(1) - cashback_rate) * net


def unit_price_cents(effective_dollars: Decimal, size: Size) -> Decimal:
    """Effective cents per base unit, rounded to 4 decimal places of a cent."""
    return (effective_dollars * 100 / size.value).quantize(UNIT_PLACES)


def display_unit(cents: Decimal) -> str:
    """¢/unit shown to 2 decimals."""
    return str(cents.quantize(DISPLAY_PLACES))


def pick_winner(unit_a: Decimal, unit_w: Decimal) -> Store:
    """Amazon wins every tie."""
    return "amazon" if unit_a <= unit_w else "walmart"


def edge(unit_winner: Decimal, unit_loser: Decimal) -> Decimal:
    """How much cheaper the winner is, as a share of the loser's unit price."""
    if unit_loser == 0:
        return Decimal(0)
    return (unit_loser - unit_winner) / unit_loser


@dataclass(frozen=True)
class Evaluation:
    status: Status
    amazon_net: NetPrice | None
    walmart_net: NetPrice | None
    amazon_effective_unit: Decimal | None
    walmart_effective_unit: Decimal | None
    winner: Store | None
    winner_channel: Channel | None
    edge_pct: Decimal | None  # None = "only option" or not compared
    cross_tier: CrossTier | None

    @property
    def winner_unit(self) -> Decimal | None:
        if self.winner == "amazon":
            return self.amazon_effective_unit
        if self.winner == "walmart":
            return self.walmart_effective_unit
        return None


def evaluate(
    amazon: AmazonOffer,
    walmart: WalmartOffer,
    amazon_size: Size,
    walmart_size: Size,
    cashback: Cashback,
    tiers: Tiers,
) -> Evaluation:
    a_net = amazon_net(amazon)
    w_net = walmart_net(walmart)

    if unit_mismatch(amazon_size, walmart_size):
        return Evaluation("unit_mismatch", a_net, w_net, None, None, None, None, None, None)

    a_unit = unit_price_cents(effective(a_net.amount, cashback.amazon), amazon_size) if a_net else None
    w_unit = unit_price_cents(effective(w_net.amount, cashback.walmart), walmart_size) if w_net else None

    if a_unit is None and w_unit is None:
        return Evaluation("unavailable", a_net, w_net, None, None, None, None, None, None)

    if a_unit is None or w_unit is None:
        winner: Store = "amazon" if a_unit is not None else "walmart"
        channel = a_net.channel if winner == "amazon" else "cart"
        return Evaluation("only_option", a_net, w_net, a_unit, w_unit, winner, channel, None, "neutral")

    winner = pick_winner(a_unit, w_unit)
    if winner == "amazon":
        e = edge(a_unit, w_unit)
        channel = a_net.channel
    else:
        e = edge(w_unit, a_unit)
        channel = "cart"
    return Evaluation("compared", a_net, w_net, a_unit, w_unit, winner, channel, e, cross_store_tier(e, tiers))
