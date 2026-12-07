"""Evaluations computed from saved observations, and the review screen built from them."""
from datetime import datetime, timedelta

import pytest

from arbiter.config import History, Settings
from arbiter.db.models import Evaluation, Observation, Run
from arbiter.evaluate import evaluate_run, evaluate_runs
from arbiter.items import ItemIn, add_item
from arbiter.review import build_review, current_run, latest_run, price_jump, run_progress
from tests.conftest import D

SEL = {"amazon": {"product_url": "https://www.amazon.com/dp/{asin}"},
       "walmart": {"product_url": "https://www.walmart.com/ip/{item_id}"}}
T0 = datetime(2026, 12, 1, 12, 0)


@pytest.fixture
def item(session):
    return add_item(session, ItemIn(name="Milk", amazon_asin="B00EXAMPL1", walmart_item_id="111",
                                    amazon_size=D(128), walmart_size=D(128), size_unit="fl_oz"))


def make_run(session, day=0, status="completed"):
    r = Run(trigger="manual", status=status, started_at=T0 + timedelta(days=day),
            finished_at=T0 + timedelta(days=day, minutes=5))
    session.add(r)
    session.commit()
    return r


def obs(session, run, item, store, price=None, available=True, **kw):
    o = Observation(run_id=run.id, item_id=item.id, store=store, available=available,
                    list_price=D(price) if price is not None else None, **kw)
    session.add(o)
    session.commit()
    return o


def test_compared_run(session, item, settings):
    run = make_run(session)
    obs(session, run, item, "amazon", "4.00")
    obs(session, run, item, "walmart", "4.50")
    [ev] = evaluate_run(session, run.id, settings)
    assert ev.winner == "amazon" and ev.winner_channel == "cart"
    assert ev.amazon_effective_unit == D("2.9688")  # 4.00 * 0.95 * 100 / 128
    assert ev.walmart_effective_unit == D("3.4233")  # 4.50 * 0.97375 * 100 / 128
    assert ev.cross_tier == "strong_buy"  # edge 13.3%
    assert ev.hist_tier == "building" and ev.hist_n == 1


def test_sns_coupon_and_walmart_cash(session, item, settings):
    run = make_run(session)
    obs(session, run, item, "amazon", "5.00", sns_price=D("4.75"), coupon_type="pct", coupon_value=D("0.10"),
        coupon_applies_to_sns=True)
    obs(session, run, item, "walmart", "4.60", walmart_cash=D("0.50"))
    [ev] = evaluate_run(session, run.id, settings)
    # Amazon S&S: 4.75 - 10% = 4.275 -> 4.06125 eff; Walmart 4.10 -> 3.9924 eff: Walmart wins
    assert ev.winner == "walmart" and ev.winner_channel == "cart"


def test_store_not_checked_or_blocked_is_only_option(session, item, settings):
    run = make_run(session)
    obs(session, run, item, "walmart", available=False, parse_warnings='["blocked"]')
    obs(session, run, item, "amazon", "4.00")
    [ev] = evaluate_run(session, run.id, settings)
    assert ev.winner == "amazon" and ev.edge_pct is None and ev.cross_tier == "neutral"

    run2 = make_run(session, day=1)
    obs(session, run2, item, "amazon", "4.00")  # Walmart not read in this run at all
    [ev2] = evaluate_run(session, run2.id, settings)
    assert ev2.winner == "amazon" and ev2.edge_pct is None


def test_both_unavailable(session, item, settings):
    run = make_run(session)
    obs(session, run, item, "amazon", available=False)
    obs(session, run, item, "walmart", available=False)
    [ev] = evaluate_run(session, run.id, settings)
    assert ev.winner is None and ev.hist_tier is None


def test_history_uses_earlier_runs_of_winning_store(session, item):
    settings = Settings(history=History(min_obs=3))
    prices = ["4.00", "4.20", "4.40", "3.80"]
    for day, p in enumerate(prices):
        run = make_run(session, day=day)
        obs(session, run, item, "amazon", p)
    assert evaluate_runs(session, settings) == [1, 2, 3, 4]
    evs = {e.run_id: e for e in session.query(Evaluation)}
    assert evs[2].hist_tier == "building" and evs[2].hist_n == 2
    assert evs[3].hist_n == 3 and evs[3].hist_tier == "high"  # 4.40 above both past prices
    assert evs[4].hist_tier == "great" and evs[4].hist_percentile == D(1)
    # Evaluating again changes nothing unless asked to recompute
    assert evaluate_runs(session, settings) == []
    assert evaluate_runs(session, settings, only_missing=False) == [1, 2, 3, 4]


def test_failed_and_running_runs_are_not_evaluated(session, item, settings):
    obs(session, make_run(session, status="failed"), item, "amazon", "4.00")
    obs(session, make_run(session, day=1, status="running"), item, "amazon", "4.00")
    assert evaluate_runs(session, settings) == []


def test_review_sections(session, item, settings):
    other = add_item(session, ItemIn(name="Bread", amazon_asin="B00EXAMPL2", walmart_item_id="222",
                                     amazon_size=D(22), walmart_size=D(22), size_unit="oz"))
    third = add_item(session, ItemIn(name="Eggs", amazon_asin="B00EXAMPL3", walmart_item_id="333",
                                     amazon_size=D(12), walmart_size=D(12), size_unit="count"))
    prev = make_run(session)
    obs(session, prev, item, "walmart", "4.50")
    run = make_run(session, day=1, status="partial")
    obs(session, run, item, "amazon", "5.00", sns_price=D("3.90"))  # S&S wins
    obs(session, run, item, "walmart", "9.50")  # +111% since last run
    obs(session, run, other, "amazon", "3.00", raw_size_text="24 oz",
        parse_warnings='["page size 24 oz differs from catalog 22"]')
    obs(session, run, other, "walmart", available=False, parse_warnings='["blocked"]')
    obs(session, run, third, "amazon", available=False, parse_warnings='["parse failed: ParseError: no price"]')
    obs(session, run, third, "walmart", available=False, parse_warnings='["blocked"]')
    evaluate_runs(session, settings)

    rv = build_review(session, run, settings, SEL)
    assert latest_run(session).id == run.id
    assert [r.item.name for r in rv.rows] == ["Milk", "Bread"]
    assert [r.item.name for r in rv.sns_picks] == ["Milk"]
    milk = rv.sns_picks[0]
    assert milk.sns and not milk.approve and milk.amazon.cart_price == D("5.00") and milk.amazon.net == D("3.90")
    assert [r.item.name for r in rv.unavailable] == ["Eggs"]
    assert rv.blocked == ["walmart"]
    msgs = [(a.item.name, a.store, a.message) for a in rv.attention]
    assert ("Bread", "amazon", "page size 24 oz differs from catalog 22") in msgs
    assert ("Eggs", "amazon", "parse failed: ParseError: no price") in msgs
    assert any(n == "Milk" and "price changed +111%" in m for n, _, m in msgs)
    assert not any(m == "blocked" for _, _, m in msgs)
    bread = rv.rows[1]
    assert bread.walmart.status == "blocked" and bread.edge is None and not bread.approve  # only option: Neutral


def test_review_preselects_buys(session, item, settings):
    run = make_run(session)
    obs(session, run, item, "amazon", "4.00")
    obs(session, run, item, "walmart", "4.50")
    evaluate_run(session, run.id, settings)
    [row] = build_review(session, run, settings, SEL).rows
    assert row.approve and row.cross_label == "Strong Buy"
    assert row.amazon.url == "https://www.amazon.com/dp/B00EXAMPL1"


def test_all_time_low_is_strict(session, item, settings):
    for day, (a, w) in enumerate([("4.00", "4.50"), ("4.00", "4.50"), ("3.90", "4.50")]):
        run = make_run(session, day=day)
        obs(session, run, item, "amazon", a)
        obs(session, run, item, "walmart", w)
    evaluate_runs(session, settings)
    runs = session.query(Run).order_by(Run.id).all()
    lows = [build_review(session, r, settings, SEL).rows[0].all_time_low for r in runs]
    assert lows == [False, False, True]


def test_price_jump():
    assert price_jump(D("4.00"), D("6.50"), D("0.5")) == D("0.625")
    assert price_jump(D("4.00"), D("6.00"), D("0.5")) is None  # exactly 50% is not over
    assert price_jump(D("4.00"), D("1.90"), D("0.5")) == D("-0.525")
    assert price_jump(None, D("1"), D("0.5")) is None


def test_current_run_and_progress(session, item, tmp_path):
    from arbiter.db.models import utcnow
    stale = Run(trigger="manual", status="running", started_at=utcnow() - timedelta(hours=3))
    session.add(stale)
    session.commit()
    assert current_run(session) is None
    live = Run(trigger="manual", status="running", started_at=utcnow())
    session.add(live)
    session.commit()
    assert current_run(session).id == live.id
    log = tmp_path / "run.jsonl"
    log.write_text('{"event": "run_started", "items": [1, 2, 3]}\n{"event": "store_started", "store": "amazon"}\n')
    obs(session, live, item, "amazon", "4.00")
    p = run_progress(session, live, log)
    assert (p.store, p.done, p.total) == ("amazon", 1, 3)
