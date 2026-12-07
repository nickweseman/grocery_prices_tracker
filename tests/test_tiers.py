from decimal import Decimal

import pytest

from arbiter.pricing.tiers import cross_store_tier, preselected, review_sort_key
from tests.conftest import D


@pytest.mark.parametrize(
    "edge,tier",
    [
        (D("0.50"), "strong_buy"),
        (D("0.10"), "strong_buy"),
        (D("0.0999"), "buy"),
        (D("0.04"), "buy"),
        (D("0.0399"), "neutral"),
        (D("0"), "neutral"),
        (None, "neutral"),
    ],
)
def test_cross_store_tier_boundaries(settings, edge, tier):
    assert cross_store_tier(edge, settings.tiers) == tier


def test_no_dollar_minimum(settings):
    # 10% edge on a $2 item is still a Strong Buy: tier depends only on edge
    assert cross_store_tier(D("0.10"), settings.tiers) == "strong_buy"


def test_custom_thresholds(settings):
    t = settings.tiers.model_copy(update={"strong_buy_edge": D("0.20"), "buy_edge": D("0.05")})
    assert cross_store_tier(D("0.10"), t) == "buy"
    assert cross_store_tier(D("0.04"), t) == "neutral"


def test_preselect(settings):
    assert preselected("strong_buy", settings.tiers)
    assert preselected("buy", settings.tiers)
    assert not preselected("neutral", settings.tiers)


def test_review_sort_order():
    rows = [
        ("neutral", "great", D("0.01")),
        ("buy", "high", D("0.05")),
        ("strong_buy", "typical", D("0.12")),
        ("buy", "great", D("0.06")),
        ("buy", "great", D("0.08")),
        ("strong_buy", "great", D("0.11")),
        ("neutral", "building", None),
    ]
    got = sorted(rows, key=lambda r: review_sort_key(*r))
    assert got == [
        ("strong_buy", "great", D("0.11")),
        ("strong_buy", "typical", D("0.12")),
        ("buy", "great", D("0.08")),
        ("buy", "great", D("0.06")),
        ("buy", "high", D("0.05")),
        ("neutral", "great", D("0.01")),
        ("neutral", "building", None),
    ]
