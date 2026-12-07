import pytest

from arbiter.stores.base import load_selectors, parse_coupon, parse_money, parse_walmart_cash
from tests.conftest import D


@pytest.mark.parametrize(
    "text,value",
    [("$4.99", D("4.99")), ("$1,234.50", D("1234.50")), ("Now $ 12", D("12")), ("79¢", D("0.79")),
     ("", None), (None, None), ("Price unavailable", None)],
)
def test_parse_money(text, value):
    assert parse_money(text) == value


@pytest.mark.parametrize(
    "text,coupon",
    [
        ("Save 15% with coupon", ("pct", D("0.15"))),
        ("Apply 5% coupon Terms", ("pct", D("0.05"))),
        ("Apply $1.00 coupon", ("amount", D("1.00"))),
        ("Save $2 with coupon (some sizes/colors)", ("amount", D("2"))),
        ("Save 15% on this item", None),  # not a coupon
        (None, None),
    ],
)
def test_parse_coupon(text, coupon):
    assert parse_coupon(text) == coupon


def test_parse_walmart_cash():
    assert parse_walmart_cash("Earn $0.50 Walmart Cash on this item") == D("0.50")
    assert parse_walmart_cash("Get $1 in Walmart Cash") == D("1")
    assert parse_walmart_cash("Walmart+ members save") is None


def test_selectors_file_has_every_field():
    sel = load_selectors()
    for f in ("product_url", "wait_for", "account", "price", "sns_price", "sns_container", "coupon",
              "availability", "unavailable_text", "sold_by", "size", "challenge", "title"):
        assert f in sel["amazon"], f
    for f in ("product_url", "wait_for", "account", "next_data", "price", "availability",
              "unavailable_text", "sold_by", "size", "walmart_cash", "coupon", "challenge", "title"):
        assert f in sel["walmart"], f
