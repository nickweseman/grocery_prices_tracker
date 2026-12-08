"""Evaluations computed from saved observations, and the review screen built from them."""
from datetime import datetime, timedelta

import pytest

from arbiter.config import History, Settings
from arbiter.db.models import Evaluation, Observation, Run
from arbiter.evaluate import evaluate_run, evaluate_runs
from arbiter.review import build_review, current_run, latest_run, price_jump, run_progress
from tests.conftest import D, add_pair, opt

SEL = {"amazon": {"product_url": "https://www.amazon.com/dp/{asin}"},
       "walmart": {"product_url": "https://www.walmart.com/ip/{item_id}"}}
T0 = datetime(2026, 12, 1, 12, 0)


@pytest.fixture
def item(session):
    return add_pair(session, name="Milk", amazon_asin="B00EXAMPL1", walmart_item_id="111",
                    amazon_size=D(128), walmart_size=D(128), size_unit="fl_oz")


def make_run(session, day=0, status="completed"):
    r = Run(trigger="manual", status=status, started_at=T0 + timedelta(days=day),
            finished_at=T0 + timedelta(days=day, minutes=5))
    session.add(r)
    session.commit()
    return r


def obs(session, run, item, store, price=None, available=True, option=None, **kw):
    """An observation of the item's preferred listing at the store (or of `option`)."""
    option = option or opt(item, store)
    o = Observation(run_id=run.id, option_id=option.id, store=option.store, available=available,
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


def test_history_series_is_each_runs_winner_at_either_store(session, item):
    """One point per run: that run's winning price, whichever store won it."""
    settings = Settings(history=History(min_obs=4))
    # Amazon eff = p * 0.95 * 100/128; Walmart eff = p * 0.97375 * 100/128
    runs = [("4.00", "4.50"),   # Amazon wins: 2.9688
            (None, "3.90"),     # Amazon not read, Walmart wins: 2.9671
            ("5.00", "4.00"),   # Walmart wins: 3.0430
            (None, None)]       # neither read: no point
    for day, (a, w) in enumerate(runs):
        run = make_run(session, day=day)
        if a:
            obs(session, run, item, "amazon", a)
        if w:
            obs(session, run, item, "walmart", w)
    today = make_run(session, day=4)
    obs(session, today, item, "amazon", "4.00")  # 2.9688 (Walmart not read)
    evaluate_runs(session, settings)
    ev = session.get(Evaluation, (today.id, item.id))
    # Past: 2.9688 (equal), 2.9671 (below), 3.0430 (above) -> (1 + 1/2) / 3 = 0.5
    assert ev.hist_n == 4 and ev.hist_percentile == D("0.5") and ev.hist_tier == "typical"


def test_failed_and_running_runs_are_not_evaluated(session, item, settings):
    obs(session, make_run(session, status="failed"), item, "amazon", "4.00")
    obs(session, make_run(session, day=1, status="running"), item, "amazon", "4.00")
    assert evaluate_runs(session, settings) == []


def test_review_sections(session, item, settings):
    other = add_pair(session, name="Bread", amazon_asin="B00EXAMPL2", walmart_item_id="222",
                     amazon_size=D(22), walmart_size=D(22), size_unit="oz")
    third = add_pair(session, name="Eggs", amazon_asin="B00EXAMPL3", walmart_item_id="333",
                     amazon_size=D(12), walmart_size=D(12), size_unit="count")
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
    log.write_text('{"event": "run_started", "items": [1, 2, 3]}\n{"event": "store_started", "store": "amazon", "total": 4}\n')
    obs(session, live, item, "amazon", "4.00")
    p = run_progress(session, live, log)
    assert (p.store, p.done, p.total) == ("amazon", 1, 4)


# ---- size options (spec: Size options) ------------------------------------------------

@pytest.fixture
def berries(session):
    """Frozen berries: 16 oz preferred at both stores, Amazon 48 oz and Walmart 40 oz as other sizes."""
    return add_pair(session, name="Frozen Berries", amazon_asin="B0BERRY016", walmart_item_id="16",
                    amazon_size=D(16), walmart_size=D(16), size_unit="oz",
                    others=[("amazon", "B0BERRY048", D(48)), ("walmart", "40", D(40))])


def other(item, store):
    return opt(item, store, role="other")


def priced(session, item, a16, w16, a48=None, w40=None, settings=None, **settings_kw):
    run = make_run(session)
    obs(session, run, item, "amazon", a16)
    obs(session, run, item, "walmart", w16)
    if a48 is not None:
        obs(session, run, item, "amazon", a48, option=other(item, "amazon"))
    if w40 is not None:
        obs(session, run, item, "walmart", w40, option=other(item, "walmart"))
    [ev] = evaluate_run(session, run.id, settings or Settings(**settings_kw))
    return run, ev


def test_other_sizes_never_change_the_winner(session, berries, settings):
    # Amazon 48 oz is far cheaper per oz, but the winner comes from the 16 oz listings only
    run, ev = priced(session, berries, "4.00", "3.80", a48="6.00")
    assert ev.winner == "walmart" and ev.amazon_option_id == opt(berries, "amazon").id
    assert ev.walmart_option_id == opt(berries, "walmart").id
    assert ev.suggest_larger_option_id == other(berries, "amazon").id
    # 6.00 * .95 / 48 = 11.875c vs 3.80 * .97375 / 16 = 23.1266c: 48.65% cheaper
    assert ev.suggest_larger_pct.quantize(D("0.0001")) == D("0.4865")
    assert ev.suggest_smaller_option_id is None


@pytest.mark.parametrize("price, suggested", [
    ("8.00", True),   # 8.00 * .95 * 100 / 48 = 15.8333c: 33% cheaper
    ("9.00", True),   # 17.8125c: exactly 25% cheaper (at the threshold)
    ("9.01", False),  # 17.8323c: 24.92% cheaper (just below)
])
def test_larger_size_threshold(session, berries, settings, price, suggested):
    # Amazon 16 oz wins at 4.00 * .95 * 100 / 16 = 23.75c (Walmart 4.50 -> 27.3867c)
    run, ev = priced(session, berries, "4.00", "4.50", a48=price)
    assert ev.winner == "amazon" and ev.amazon_effective_unit == D("23.75")
    assert (ev.suggest_larger_option_id == other(berries, "amazon").id) is suggested
    if price == "9.00":
        assert ev.suggest_larger_pct == D("0.25")


def test_per_item_threshold_overrides_config(session, settings):
    item = add_pair(session, name="Mango", amazon_asin="B0MANGO016", walmart_item_id="61", amazon_size=D(16),
                    walmart_size=D(16), size_unit="oz", others=[("walmart", "62", D(48))],
                    suggest_larger_threshold=D("0.10"))
    run = make_run(session)
    obs(session, run, item, "amazon", "4.00")
    obs(session, run, item, "walmart", "4.20")
    obs(session, run, item, "walmart", "10.50", option=other(item, "walmart"))  # ~16.7% cheaper per oz
    [ev] = evaluate_run(session, run.id, settings)
    assert ev.suggest_larger_option_id == other(item, "walmart").id


def test_smaller_size_suggested_at_same_or_cheaper_unit_price(session, settings):
    # Ham: 16 oz preferred at Walmart only; 9 oz at Amazon and Walmart as other sizes
    ham = add_pair(session, name="Honey Ham", amazon_asin=None, walmart_item_id="1600", walmart_size=D(16),
                   size_unit="oz", others=[("amazon", "B0HAM00009", D(9)), ("walmart", "900", D(9))])
    run = make_run(session)
    obs(session, run, ham, "walmart", "6.40")  # 6.40 * .97375 / 16 = 38.95c
    obs(session, run, ham, "walmart", "3.60", option=other(ham, "walmart"))  # 3.60 * .97375 / 9 = 38.95c: same
    obs(session, run, ham, "amazon", "4.00", option=other(ham, "amazon"))  # 4.00 * .95 / 9 = 42.2222c: dearer
    [ev] = evaluate_run(session, run.id, settings)
    assert ev.winner == "walmart" and ev.edge_pct is None and ev.cross_tier == "neutral"  # only store at 16 oz
    assert ev.amazon_option_id is None
    assert ev.suggest_smaller_option_id == other(ham, "walmart").id and ev.suggest_smaller_pct == 0
    assert ev.suggest_larger_option_id is None

    run2 = make_run(session, day=1)
    obs(session, run2, ham, "walmart", "6.40")
    obs(session, run2, ham, "walmart", "3.61", option=other(ham, "walmart"))  # a cent dearer per pack: not suggested
    [ev2] = evaluate_run(session, run2.id, settings)
    assert ev2.suggest_smaller_option_id is None


def test_preferred_unavailable_at_both_stores_is_not_upsized(session, berries, settings):
    run = make_run(session)
    obs(session, run, berries, "amazon", available=False)
    obs(session, run, berries, "walmart", available=False)
    obs(session, run, berries, "walmart", "5.00", option=other(berries, "walmart"))
    [ev] = evaluate_run(session, run.id, settings)
    assert ev.winner is None and ev.suggest_larger_option_id is None
    rv = build_review(session, run, settings, SEL)
    [row] = rv.unavailable
    assert [(c.option.listing_id, c.cart_price) for c in row.other_sizes] == [("40", D("5.00"))]
    assert row.chosen is None


def test_item_without_other_sizes_behaves_like_a_pair(session, item, settings):
    run, ev = priced(session, item, "4.00", "4.50")
    assert ev.winner == "amazon" and ev.suggest_larger_option_id is None and ev.suggest_smaller_option_id is None


def test_review_row_choices_and_tips(session, berries, settings):
    run, ev = priced(session, berries, "4.00", "3.80", a48="6.00", w40="8.00")
    [row] = build_review(session, run, settings, SEL).rows
    assert row.chosen == opt(berries, "walmart").id
    labels = {c.label for c in row.choices}
    assert labels == {"Amazon 16 oz", "Walmart 16 oz", "Amazon 48 oz (other size)", "Walmart 40 oz (other size)"}
    [tip] = row.tips
    assert tip.larger and tip.choice.option.listing_id == "B0BERRY048" and tip.extra_cost == D("2.20")


def test_ignored_note_is_per_listing(session, berries, settings):
    from arbiter.db.models import IgnoredWarning
    run = make_run(session)
    w = '["page size 40 oz differs from catalog 16"]'
    obs(session, run, berries, "walmart", "3.80", parse_warnings=w)
    obs(session, run, berries, "walmart", "8.00", option=other(berries, "walmart"), parse_warnings=w)
    evaluate_run(session, run.id, settings)
    session.add(IgnoredWarning(option_id=opt(berries, "walmart").id, message="page size 40 oz differs from catalog 16"))
    session.commit()
    rv = build_review(session, run, settings, SEL)
    assert [(a.option.listing_id, a.message) for a in rv.attention] == [("40", "page size 40 oz differs from catalog 16")]
    assert rv.ignored == 1
