"""Step 1: net price per store, after coupons, Subscribe & Save and Walmart Cash."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

ZERO = Decimal("0")

CouponType = Literal["pct", "amount"]
Channel = Literal["cart", "sns"]


@dataclass(frozen=True)
class Coupon:
    """A clippable coupon. For 'pct', value is a fraction (0.15 = 15% off)."""

    type: CouponType
    value: Decimal

    def __post_init__(self):
        if self.type not in ("pct", "amount"):
            raise ValueError(f"bad coupon type {self.type!r}")
        if self.value < 0 or (self.type == "pct" and self.value > 1):
            raise ValueError(f"bad coupon value {self.value}")


def apply_coupon(price: Decimal, coupon: Coupon | None) -> Decimal:
    """Percentage coupons apply to the price they sit on; dollar coupons subtract directly."""
    if coupon is None:
        return price
    if coupon.type == "pct":
        return price - price * coupon.value
    return price - coupon.value


def floor_zero(x: Decimal) -> Decimal:
    return x if x > ZERO else ZERO


@dataclass(frozen=True)
class AmazonOffer:
    available: bool
    list_price: Decimal | None = None
    sns_price: Decimal | None = None
    coupon: Coupon | None = None
    coupon_applies_to_sns: bool = False
    coupon_applies_to_cart: bool = True  # False: a Subscribe & Save-only coupon


@dataclass(frozen=True)
class WalmartOffer:
    available: bool
    price: Decimal | None = None
    walmart_cash: Decimal = ZERO
    coupon: Coupon | None = None


@dataclass(frozen=True)
class NetPrice:
    amount: Decimal
    channel: Channel


def amazon_net(offer: AmazonOffer) -> NetPrice | None:
    """Lower of cart price and S&S price. Ties go to the cart (S&S items are not carted).

    Returns None when the item is unavailable or shows no price.
    """
    if not offer.available:
        return None
    options: list[NetPrice] = []
    if offer.list_price is not None:
        c = offer.coupon if offer.coupon_applies_to_cart else None
        options.append(NetPrice(floor_zero(apply_coupon(offer.list_price, c)), "cart"))
    if offer.sns_price is not None:
        c = offer.coupon if offer.coupon_applies_to_sns else None
        options.append(NetPrice(floor_zero(apply_coupon(offer.sns_price, c)), "sns"))
    if not options:
        return None
    # min() keeps the first of equal elements, and "cart" is appended first.
    return min(options, key=lambda n: n.amount)


def walmart_net(offer: WalmartOffer) -> NetPrice | None:
    """price − Walmart coupon − Walmart Cash, never below zero."""
    if not offer.available or offer.price is None:
        return None
    net = apply_coupon(offer.price, offer.coupon) - offer.walmart_cash
    return NetPrice(floor_zero(net), "cart")
