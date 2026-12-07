"""Steps 2-4: cashback, unit price, winner, edge, and full evaluation."""
from decimal import Decimal

import pytest

from arbiter.pricing.compare import display_unit, edge, effective, evaluate, pick_winner, unit_price_cents
from arbiter.pricing.net import AmazonOffer, Coupon, WalmartOffer
from arbiter.pricing.units import Size
from tests.conftest import D

OZ16 = Size(D(16), "oz")


def ev(settings, a, w, a_size=OZ16, w_size=OZ16):
    return evaluate(a, w, a_size, w_size, settings.cashback, settings.tiers)


# --- cashback ---------------------------------------------------------------

def test_amazon_cashback_5pct(settings):
    assert effective(D("10.00"), settings.cashback.amazon) == D("9.5")


def test_walmart_cashback_2_625pct(settings):
    assert effective(D("10.00"), settings.cashback.walmart) == D("9.7375")


def test_cashback_rates_are_exact_decimals(settings):
    assert settings.cashback.walmart == Decimal("0.02625")
    assert 1 - settings.cashback.walmart == Decimal("0.97375")


# --- unit price -------------------------------------------------------------

def test_unit_price_in_cents_4dp():
    # 3.408125 $ / 32 oz = 10.650390625 ¢/oz -> 10.6504
    assert unit_price_cents(D("3.408125"), Size(D(32), "oz")) == D("10.6504")


def test_display_unit_2dp():
    assert display_unit(D("10.6504")) == "10.65"


# --- winner and edge --------------------------------------------------------

def test_tie_goes_to_amazon():
    assert pick_winner(D("5.0000"), D("5.0000")) == "amazon"
    assert pick_winner(D("5.0001"), D("5.0000")) == "walmart"


def test_edge_formula():
    assert edge(D(90), D(100)) == D("0.1")


def test_edge_zero_loser():
    assert edge(D(0), D(0)) == 0


def test_same_size_2_5pct_rule_amazon_wins_at_exactly_2_5pct_higher(settings):
    # 10.25 × 0.95 = 9.7375 = 10.00 × 0.97375 -> tie -> Amazon
    r = ev(settings, AmazonOffer(True, D("10.25")), WalmartOffer(True, D("10.00")))
    assert r.amazon_effective_unit == r.walmart_effective_unit
    assert r.winner == "amazon" and r.edge_pct == 0 and r.cross_tier == "neutral"


def test_same_size_2_5pct_rule_walmart_wins_just_above(settings):
    r = ev(settings, AmazonOffer(True, D("10.26")), WalmartOffer(True, D("10.00")))
    assert r.winner == "walmart"


def test_different_sizes_unit_comparison(settings):
    # A: 4.00 × 0.95 = 3.80 / 16 oz = 23.75 ¢/oz
    # W: 3.50 × 0.97375 = 3.408125 / 32 oz = 10.6504 ¢/oz
    r = ev(settings, AmazonOffer(True, D("4.00")), WalmartOffer(True, D("3.50")), OZ16, Size(D(32), "oz"))
    assert r.amazon_effective_unit == D("23.7500")
    assert r.walmart_effective_unit == D("10.6504")
    assert r.winner == "walmart" and r.winner_channel == "cart"
    assert r.edge_pct == (D("23.75") - D("10.6504")) / D("23.75")
    assert r.cross_tier == "strong_buy"
    assert r.status == "compared"


def test_edge_exactly_10pct_is_strong_buy(settings):
    # A: 20.00 × 0.95 = 19.00 / 19 = 100 ¢; W: 36.00 × 0.97375 = 35.055 / 38.95 = 90 ¢
    r = ev(settings, AmazonOffer(True, D("20.00")), WalmartOffer(True, D("36.00")),
           Size(D(19), "oz"), Size(D("38.95"), "oz"))
    assert (r.amazon_effective_unit, r.walmart_effective_unit) == (D(100), D(90))
    assert r.winner == "walmart" and r.edge_pct == D("0.1") and r.cross_tier == "strong_buy"


def test_edge_exactly_4pct_is_buy(settings):
    # A: 19.20 × 0.95 = 18.24 / 19 = 96 ¢; W: 40.00 × 0.97375 = 38.95 / 38.95 = 100 ¢
    r = ev(settings, AmazonOffer(True, D("19.20")), WalmartOffer(True, D("40.00")),
           Size(D(19), "oz"), Size(D("38.95"), "oz"))
    assert (r.amazon_effective_unit, r.walmart_effective_unit) == (D(96), D(100))
    assert r.winner == "amazon" and r.edge_pct == D("0.04") and r.cross_tier == "buy"


def test_sns_winner_channel(settings):
    r = ev(settings, AmazonOffer(True, D("10.00"), sns_price=D("8.00")), WalmartOffer(True, D("10.00")))
    assert r.winner == "amazon" and r.winner_channel == "sns"
    # 8.00 × 0.95 = 7.60 / 16 = 47.5 ¢; W 9.7375/16 = 60.8594 ¢
    assert r.amazon_effective_unit == D("47.5000")
    assert r.walmart_effective_unit == D("60.8594")


def test_coupons_and_walmart_cash_flow_through(settings):
    a = AmazonOffer(True, D("5.00"), coupon=Coupon("pct", D("0.20")))          # 4.00 -> 3.80
    w = WalmartOffer(True, D("4.50"), walmart_cash=D("0.50"))                  # 4.00 -> 3.895
    r = ev(settings, a, w)
    assert r.amazon_net.amount == D("4.00") and r.walmart_net.amount == D("4.00")
    assert r.amazon_effective_unit == D("23.7500")
    assert r.walmart_effective_unit == D("24.3438")  # 3.895/16 = 0.24343750 $ -> 24.34375 ¢
    assert r.winner == "amazon"


def test_only_option_amazon_unavailable(settings):
    r = ev(settings, AmazonOffer(False), WalmartOffer(True, D("3.00")))
    assert r.status == "only_option" and r.winner == "walmart"
    assert r.edge_pct is None and r.cross_tier == "neutral"


def test_only_option_walmart_blocked(settings):
    r = ev(settings, AmazonOffer(True, D("3.00"), sns_price=D("2.50")), WalmartOffer(False))
    assert r.status == "only_option" and r.winner == "amazon" and r.winner_channel == "sns"
    assert r.edge_pct is None and r.cross_tier == "neutral"


def test_both_unavailable(settings):
    r = ev(settings, AmazonOffer(False), WalmartOffer(False))
    assert r.status == "unavailable" and r.winner is None and r.cross_tier is None


def test_unit_mismatch_excluded(settings):
    r = ev(settings, AmazonOffer(True, D("3")), WalmartOffer(True, D("3")), Size(D(16), "oz"), Size(D(16), "fl_oz"))
    assert r.status == "unit_mismatch" and r.winner is None and r.edge_pct is None


def test_custom_cashback_from_config(settings):
    cb = settings.cashback.model_copy(update={"amazon": D("0"), "walmart": D("0")})
    r = evaluate(AmazonOffer(True, D("10.01")), WalmartOffer(True, D("10.00")), OZ16, OZ16, cb, settings.tiers)
    assert r.winner == "walmart"
