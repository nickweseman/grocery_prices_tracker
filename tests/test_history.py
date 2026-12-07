from datetime import datetime, timedelta

import pytest

from arbiter.pricing.history import PricePoint, historical_tier, is_all_time_low, percentile
from tests.conftest import D

NOW = datetime(2026, 12, 7, 6, 0)


def series(values, start_days_ago=None):
    start_days_ago = start_days_ago or len(values)
    return [PricePoint(NOW - timedelta(days=start_days_ago - i), D(v)) for i, v in enumerate(values)]


PAST10 = series(range(10, 20))  # 10..19 ¢/oz


def test_percentile_above_plus_half_ties():
    assert percentile(D("11.5"), [D(x) for x in range(10, 20)]) == D("0.8")
    assert percentile(D(12), [D(x) for x in range(10, 20)]) == D("0.75")  # 7 above + 1 tie/2
    assert percentile(D(9), [D(10), D(11)]) == D("1")
    assert percentile(D(20), [D(10), D(11)]) == D("0")
    assert percentile(D(10), [D(10), D(10)]) == D("0.5")


@pytest.mark.parametrize(
    "today,tier,pct",
    [
        (9, "great", "1"),         # cheaper than everything
        ("11.5", "great", "0.8"),  # 8/10 above -> exactly the 20% cutoff
        (12, "typical", "0.75"),   # 7 above + 1 tie counted half
        (13, "typical", "0.65"),
        (17, "typical", "0.25"),
        ("17.5", "high", "0.2"),   # 2/10 above -> exactly the 20% cutoff
        (25, "high", "0"),
    ],
)
def test_hist_tier_boundaries(settings, today, tier, pct):
    r = historical_tier(D(today), PAST10, NOW, settings.history)
    assert (r.tier, r.percentile, r.n) == (tier, D(pct), 11)


def test_building_history_until_min_obs(settings):
    r = historical_tier(D(10), series([10] * 6), NOW, settings.history)
    assert r.tier == "building" and r.percentile is None and r.n == 7
    assert r.label(settings.history) == "Building history, 7/8"
    r = historical_tier(D(10), series([10] * 7), NOW, settings.history)
    assert r.tier != "building" and r.n == 8


def test_flat_price_is_typical(settings):
    r = historical_tier(D("3.25"), series(["3.25"] * 10), NOW, settings.history)
    assert (r.tier, r.percentile) == ("typical", D("0.5"))


def test_window_drops_old_points(settings):
    old = [PricePoint(NOW - timedelta(days=400 + i), D(5)) for i in range(20)]
    r = historical_tier(D(10), old + series([12] * 3), NOW, settings.history)
    assert r.tier == "building" and r.n == 4


def test_all_time_low():
    assert is_all_time_low(D("9.99"), [D(10), D(11)])
    assert is_all_time_low(D("9.9999"), [D(10), D(11)])        # smallest step below the low
    assert not is_all_time_low(D(10), [D(10), D(11)])          # tie with the old low: not a new low
    assert not is_all_time_low(D("10.01"), [D(10), D(11)])
    assert not is_all_time_low(D(1), [])                       # first observation


def test_unchanged_price_is_never_all_time_low():
    # e.g. Amazon bread at $3.96 in run 2 and run 4 -> 17.1000 ¢/oz both times
    assert not is_all_time_low(D("17.1000"), [D("17.1000")])
    assert not is_all_time_low(D("17.1000"), [D("17.1000")] * 30)
