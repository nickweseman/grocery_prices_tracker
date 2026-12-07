"""Step 1: net price per store."""
import pytest

from arbiter.pricing.net import AmazonOffer, Coupon, WalmartOffer, amazon_net, apply_coupon, walmart_net
from tests.conftest import D


def test_pct_coupon_applies_to_price():
    assert apply_coupon(D("10.00"), Coupon("pct", D("0.15"))) == D("8.5")


def test_amount_coupon_subtracts():
    assert apply_coupon(D("10.00"), Coupon("amount", D("1.50"))) == D("8.50")


def test_no_coupon():
    assert apply_coupon(D("10.00"), None) == D("10.00")


@pytest.mark.parametrize("kind,value", [("pct", D("1.5")), ("amount", D("-1")), ("bogus", D("1"))])
def test_invalid_coupon(kind, value):
    with pytest.raises(ValueError):
        Coupon(kind, value)


def test_amazon_cart_only():
    n = amazon_net(AmazonOffer(True, list_price=D("4.99")))
    assert (n.amount, n.channel) == (D("4.99"), "cart")


def test_amazon_cart_with_amount_coupon():
    n = amazon_net(AmazonOffer(True, list_price=D("10.00"), coupon=Coupon("amount", D("2.00"))))
    assert (n.amount, n.channel) == (D("8.00"), "cart")


def test_amazon_sns_wins_when_lower():
    n = amazon_net(AmazonOffer(True, list_price=D("10.00"), sns_price=D("9.50")))
    assert (n.amount, n.channel) == (D("9.50"), "sns")


def test_amazon_coupon_not_applied_to_sns_unless_page_says_so():
    # cart 10.00 − 10% = 9.00 beats S&S 9.50 (coupon not on S&S)
    n = amazon_net(AmazonOffer(True, D("10.00"), D("9.50"), Coupon("pct", D("0.10")), coupon_applies_to_sns=False))
    assert (n.amount, n.channel) == (D("9.00"), "cart")


def test_amazon_coupon_applied_to_sns_when_page_says_so():
    # S&S 9.50 − 10% = 8.55 beats cart 9.00
    n = amazon_net(AmazonOffer(True, D("10.00"), D("9.50"), Coupon("pct", D("0.10")), coupon_applies_to_sns=True))
    assert (n.amount, n.channel) == (D("8.55"), "sns")


def test_amazon_cart_wins_cart_vs_sns_tie():
    n = amazon_net(AmazonOffer(True, list_price=D("10.00"), sns_price=D("10.00")))
    assert n.channel == "cart"


def test_amazon_sns_only_listing():
    n = amazon_net(AmazonOffer(True, list_price=None, sns_price=D("7.00")))
    assert (n.amount, n.channel) == (D("7.00"), "sns")


def test_amazon_never_below_zero():
    assert amazon_net(AmazonOffer(True, list_price=D("1.00"), coupon=Coupon("amount", D("2.00")))).amount == D("0")


def test_amazon_unavailable_or_no_price():
    assert amazon_net(AmazonOffer(False, list_price=D("5"))) is None
    assert amazon_net(AmazonOffer(True)) is None


def test_walmart_amount_coupon_and_cash():
    n = walmart_net(WalmartOffer(True, D("10.00"), walmart_cash=D("0.50"), coupon=Coupon("amount", D("1.00"))))
    assert (n.amount, n.channel) == (D("8.50"), "cart")


def test_walmart_pct_coupon_on_price_then_cash():
    n = walmart_net(WalmartOffer(True, D("10.00"), walmart_cash=D("1.00"), coupon=Coupon("pct", D("0.10"))))
    assert n.amount == D("8.00")


def test_walmart_never_below_zero():
    assert walmart_net(WalmartOffer(True, D("2.00"), walmart_cash=D("3.00"))).amount == D("0")


def test_walmart_unavailable():
    assert walmart_net(WalmartOffer(False, D("2.00"))) is None
    assert walmart_net(WalmartOffer(True, None)) is None
