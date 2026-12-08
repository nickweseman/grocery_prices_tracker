"""Estimated savings against buying everything at Walmart."""
from decimal import ROUND_HALF_UP, Decimal

import pytest
from fastapi.testclient import TestClient

from arbiter.db.models import CartPlan
from arbiter.savings import run_savings, savings_history
from tests.conftest import D, add_pair, opt
from tests.test_evaluate import SEL, make_run, obs


def milk(s, **kw):
    return add_pair(s, name=kw.pop("name", "Milk"), amazon_asin=kw.pop("asin", "B00EXAMPL1"),
                    walmart_item_id=kw.pop("wid", "111"), amazon_size=D(128), walmart_size=D(128),
                    size_unit="fl_oz", **kw)


def cart(s, run, item, store="amazon", qty=1, added_ok=True, option=None):
    option = option or opt(item, store)
    s.add(CartPlan(run_id=run.id, option_id=option.id, store=option.store, qty=qty, source="approved",
                   added_ok=added_ok))
    s.commit()


def expected(settings, amazon, walmart, size, qty):
    """Same sizes at both stores: the price difference after cashback, times quantity."""
    a = Decimal(amazon) * (1 - settings.cashback.amazon)
    w = Decimal(walmart) * (1 - settings.cashback.walmart)
    return ((w - a) * qty).quantize(Decimal("0.01"), ROUND_HALF_UP)


def test_different_sizes_compare_the_same_amount(session, settings):
    item = add_pair(session, name="Strawberries", amazon_asin="B00EXAMPL1", walmart_item_id="111",
                    amazon_size=D(16), walmart_size=D(32), size_unit="oz")
    run = make_run(session)
    obs(session, run, item, "amazon", "3.00")
    obs(session, run, item, "walmart", "8.00")  # 32 oz: 16 oz of it costs half
    cart(session, run, item)
    [i] = run_savings(session, run, settings).items
    a = D("3.00") * (1 - settings.cashback.amazon)
    w_half = D("8.00") * (1 - settings.cashback.walmart) / 2
    assert i.saved == (w_half - a).quantize(Decimal("0.01"), ROUND_HALF_UP)


def test_larger_amazon_size_compares_with_the_preferred_walmart_size(session, settings):
    item = add_pair(session, name="Berries", amazon_asin="B00EXAMPL1", walmart_item_id="111", amazon_size=D(16),
                    walmart_size=D(16), size_unit="oz", others=[("amazon", "B00EXAMPL9", D(48))])
    run = make_run(session)
    obs(session, run, item, "walmart", "4.00")
    big = opt(item, "amazon", role="other")
    obs(session, run, item, "amazon", "9.00", option=big)
    cart(session, run, item, option=big)  # the user switched the row to the 48 oz bag
    [i] = run_savings(session, run, settings).items
    w_for_48 = D("4.00") * (1 - settings.cashback.walmart) * 3
    assert i.saved == (w_for_48 - D("9.00") * (1 - settings.cashback.amazon)).quantize(Decimal("0.01"), ROUND_HALF_UP)


def test_item_not_sold_at_walmart_saves_nothing(session, settings):
    item = add_pair(session, name="Amazon only", amazon_asin="B00EXAMPL1", walmart_item_id=None, amazon_size=D(16))
    run = make_run(session)
    obs(session, run, item, "amazon", "3.00")
    cart(session, run, item)
    [i] = run_savings(session, run, settings).items
    assert i.saved == 0 and i.note == "not sold at Walmart"


def test_amazon_cart_item_saves_the_walmart_difference(session, settings):
    item = milk(session)
    run = make_run(session)
    obs(session, run, item, "amazon", "4.00")
    obs(session, run, item, "walmart", "4.50")
    cart(session, run, item, qty=2)
    rs = run_savings(session, run, settings)
    [i] = rs.items
    assert i.saved == expected(settings, "4.00", "4.50", 128, 2) and i.saved > 0 and i.note is None
    assert rs.total == i.saved


def test_only_added_amazon_items_count(session, settings):
    item = milk(session)
    other = milk(session, name="Eggs", asin="B00EXAMPL2", wid="222")
    run = make_run(session)
    for it in (item, other):
        obs(session, run, it, "amazon", "4.00")
        obs(session, run, it, "walmart", "4.50")
    cart(session, run, item, store="walmart")  # Walmart is the baseline: nothing saved
    cart(session, run, other, added_ok=False)  # the add failed: not bought
    assert run_savings(session, run, settings).items == []
    assert savings_history(session, settings).runs == []


def test_dearer_amazon_is_negative_and_missing_walmart_is_zero(session, settings):
    dear = milk(session)
    alone = milk(session, name="Eggs", asin="B00EXAMPL2", wid="222")
    run = make_run(session)
    obs(session, run, dear, "amazon", "5.00")
    obs(session, run, dear, "walmart", "4.00")
    obs(session, run, alone, "amazon", "3.00")
    obs(session, run, alone, "walmart", None, available=False)
    cart(session, run, dear)
    cart(session, run, alone)
    by = {i.name: i for i in run_savings(session, run, settings).items}
    assert by["Milk"].saved == expected(settings, "5.00", "4.00", 128, 1) < 0
    assert by["Eggs"].saved == 0 and by["Eggs"].note == "no Walmart price that day"


def test_subscribe_and_save_price_is_not_used_for_cart_items(session, settings):
    item = milk(session)
    run = make_run(session)
    obs(session, run, item, "amazon", "4.00", sns_price=D("3.00"))
    obs(session, run, item, "walmart", "4.50")
    cart(session, run, item)
    [i] = run_savings(session, run, settings).items
    assert i.saved == expected(settings, "4.00", "4.50", 128, 1)


def test_history_totals_runs_and_months(session, settings):
    item = milk(session)
    for day, price in ((0, "4.00"), (1, "4.20"), (40, "4.10")):
        run = make_run(session, day=day)
        obs(session, run, item, "amazon", price)
        obs(session, run, item, "walmart", "4.50")
        cart(session, run, item)
    h = savings_history(session, settings)
    assert [r.run.id for r in h.runs] == [3, 2, 1]
    assert h.total == sum(expected(settings, p, "4.50", 128, 1) for p in ("4.00", "4.20", "4.10"))
    assert len(h.months) == 2 and sum(m.saved for m in h.months) == h.total
    assert sum(m.runs for m in h.months) == 3


@pytest.fixture
def client(db_path, tmp_path):
    from arbiter.web.app import create_app
    from tests.test_web import FakeLauncher
    cfg = tmp_path / "config.yaml"
    cfg.write_text("{}\n")
    return TestClient(create_app(db_path, cfg, tmp_path / "data", launcher=FakeLauncher(), selectors=SEL),
                      base_url="http://127.0.0.1:8765")


def test_savings_pages(client, session, settings):
    r = client.get("/savings")
    assert r.status_code == 200 and "Nothing has been added to the Amazon cart yet" in r.text
    item = milk(session)
    run = make_run(session)
    obs(session, run, item, "amazon", "4.00")
    obs(session, run, item, "walmart", "4.50")
    cart(session, run, item, qty=2)
    saved = f"${expected(settings, '4.00', '4.50', 128, 2):.2f}"
    assert saved in client.get("/savings").text
    assert f"Saved to date: {saved}" in client.get("/").text
    assert saved in client.get("/runs").text
    assert saved in client.get(f"/runs/{run.id}").text and "Milk" in client.get(f"/runs/{run.id}").text


def test_negative_money_format():
    from arbiter.web.app import money
    assert money(D("-1.5")) == "−$1.50" and money(D("2")) == "$2.00" and money(None) == "–"
