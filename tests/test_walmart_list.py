"""Walmart list mode: offer extraction and the run job's list loop (no browser)."""
import json
import random

import pytest
from sqlalchemy import select

from arbiter.browser.pacing import Pacer
from arbiter.config import Browser
from arbiter.db.models import Observation, Run, Option
from arbiter.pricecheck import DebugSaver, check_store_list
from arbiter.runlog import RunLog
from arbiter.stores.base import Blocked, Offer, ParseError, SignedOut
from arbiter.stores.walmart_list import ListRead, list_items_from, offer_from_list_item
from tests.conftest import D, add_pair, opt

FAST = Browser(page_delay_sec=[0, 0], burst_pause_sec=[0, 0])


def li(item_id, price=3.48, status="IN_STOCK", name="Milk, 1 gal", **extra):
    return {"product": {"usItemId": item_id, "name": name, "availabilityStatusV2": {"value": status},
                        "priceInfo": {"currentPrice": {"price": price}}, **extra}}


def test_offer_in_stock():
    item_id, o = offer_from_list_item(li("123", 3.48))
    assert item_id == "123" and o.available and o.list_price == D("3.48") and o.raw_size_text == "Milk, 1 gal"


def test_offer_out_of_stock():
    _, o = offer_from_list_item(li("123", 3.48, status="OUT_OF_STOCK"))
    assert o.available is False and "OUT_OF_STOCK" in o.warnings[0]


def test_offer_walmart_cash_from_rewards_text():
    _, o = offer_from_list_item(li("1", rewards={"message": "Earn $0.50 Walmart Cash"}))
    assert o.walmart_cash == D("0.50") and "check Walmart Cash" in o.warnings[0]


def test_offer_walmart_cash_from_amount_field():
    _, o = offer_from_list_item(li("1", rewards={"rewardAmount": 0.25}))
    assert o.walmart_cash == D("0.25")


def test_list_items_from_nested_response():
    payload = {"data": {"shoppingListDetails": {"items": {"listItems": [li("9")]}}}}
    assert len(list_items_from(payload)) == 1


# --- job loop ---------------------------------------------------------------

class FakeListAdapter:
    store = "walmart"
    page = None

    def __init__(self, results):
        self.results = list(results)
        self.calls = 0

    def read_list(self):
        self.calls += 1
        r = self.results.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


@pytest.fixture
def items(session):
    return [add_pair(session, name=f"Item {i}", amazon_asin=f"B00EXAMPL{i}", walmart_item_id=str(100 + i),
                     amazon_size=D(128), walmart_size=D(128), size_unit="fl_oz")
            for i in range(1, 4)]


@pytest.fixture
def run_id(session):
    r = Run(trigger="manual")
    session.add(r)
    session.commit()
    return r.id


def go(session, run_id, adapter, items):
    pacer = Pacer(FAST, random.Random(1), sleep=lambda s: None)
    options = [opt(p, "walmart") for p in items]
    return check_store_list(session, run_id, adapter, options, pacer, RunLog(None), DebugSaver(None))


def offers(*ids, price="3.48"):
    return {i: Offer("walmart", True, list_price=D(price), raw_size_text="Milk, 1 gal") for i in ids}


def obs(session, run_id):
    """Observations by item (product) id."""
    return {session.get(Option, o.option_id).product_id: o
            for o in session.scalars(select(Observation).where(Observation.run_id == run_id))}


def test_one_page_reads_every_item(session, run_id, items):
    a = FakeListAdapter([ListRead(offers("101", "102", "103", "999"), 4)])
    r = go(session, run_id, a, items)
    assert (r.status, r.read, r.failed, r.pages, a.calls) == ("ok", 3, 0, 1, 1)
    o = obs(session, run_id)
    assert all(o[i.id].list_price == D("3.48") and o[i.id].parse_warnings is None for i in items)


def test_item_missing_from_list(session, run_id, items):
    r = go(session, run_id, FakeListAdapter([ListRead(offers("101", "102"), 2)]), items)
    assert r.read == 2 and r.failed == 1
    assert "not on the Walmart list" in json.loads(obs(session, run_id)[items[2].id].parse_warnings)[0]
    assert any("not on the Walmart list" in w for w in r.warnings)


def test_partial_list_warning_passes_through(session, run_id, items):
    read = ListRead(offers("101", "102", "103"), 40, warnings=["Walmart list holds 40 items but only 3 were read"])
    r = go(session, run_id, FakeListAdapter([read]), items)
    assert any("only 3 were read" in w for w in r.warnings)


def test_blocked(session, run_id, items):
    r = go(session, run_id, FakeListAdapter([Blocked("press and hold")]), items)
    assert r.status == "blocked" and r.skipped == 3
    assert all(json.loads(o.parse_warnings) == ["blocked"] for o in obs(session, run_id).values())


def test_signed_out(session, run_id, items):
    r = go(session, run_id, FakeListAdapter([SignedOut("sign in")]), items)
    assert r.status == "signed_out" and r.skipped == 3


def test_retry_once_then_success(session, run_id, items):
    a = FakeListAdapter([ParseError("no data"), ListRead(offers("101", "102", "103"), 3)])
    r = go(session, run_id, a, items)
    assert r.read == 3 and a.calls == 2 and r.pages == 2


def test_two_failures_record_every_item(session, run_id, items):
    r = go(session, run_id, FakeListAdapter([ParseError("x"), ParseError("y")]), items)
    assert r.failed == 3 and r.read == 0
    assert any("could not be read" in w for w in r.warnings)
    assert all("parse failed" in json.loads(o.parse_warnings)[0] for o in obs(session, run_id).values())


def test_size_check_applies(session, run_id, items):
    read = ListRead({**offers("102", "103"), "101": Offer("walmart", True, list_price=D("3"), raw_size_text="Milk, 0.5 gal")}, 3)
    go(session, run_id, FakeListAdapter([read]), items)
    assert "differs from catalog" in json.loads(obs(session, run_id)[items[0].id].parse_warnings)[0]


# --- scrolling: only when the list holds more items than have loaded ---------

import arbiter.stores.walmart_list as wl  # noqa: E402


class FakePage:
    def __init__(self, bottom_after=99):
        self.wheels = 0
        self.bottom_after = bottom_after

    def on(self, *a): pass
    def remove_listener(self, *a): pass
    def goto(self, *a, **k): pass
    def wait_for_timeout(self, ms): pass

    @property
    def mouse(self):
        page = self

        class M:
            def wheel(self, dx, dy):
                page.wheels += 1
        return M()

    def evaluate(self, js):
        return self.wheels >= self.bottom_after


def run_adapter(monkeypatch, reads, page):
    seq = iter(reads)
    monkeypatch.setattr(wl, "check_page", lambda p, s: None)
    monkeypatch.setattr(wl, "parse_walmart_list", lambda p, s, payloads=(): next(seq))
    return wl.WalmartListAdapter(page, {}, "https://www.walmart.com/lists/WL/x", random.Random(1)).read_list()


def test_no_scrolling_when_whole_list_loaded(monkeypatch):
    page = FakePage()
    r = run_adapter(monkeypatch, [ListRead(offers("1", "2", "3", "4", "5"), 5)], page)
    assert page.wheels == 0 and len(r.offers) == 5


def test_scrolls_until_all_items_loaded(monkeypatch):
    ids = [str(i) for i in range(40)]
    reads = [ListRead(offers(*ids[:20]), 40), ListRead(offers(*ids[:30]), 40), ListRead(offers(*ids), 40)]
    page = FakePage()
    r = run_adapter(monkeypatch, reads, page)
    assert page.wheels == 2 and len(r.offers) == 40


def test_stops_at_bottom_when_nothing_new_loads(monkeypatch):
    ids = [str(i) for i in range(40)]
    stuck = ListRead(offers(*ids[:20]), 40)
    page = FakePage(bottom_after=2)
    r = run_adapter(monkeypatch, [stuck] * 10, page)
    assert page.wheels == 2 and len(r.offers) == 20  # gave up at the bottom; the run will warn


def test_scrolling_is_capped(monkeypatch):
    ids = [str(i) for i in range(40)]
    growing = [ListRead(offers(*ids[: 20 + i]), 40) for i in range(10)]
    page = FakePage()
    run_adapter(monkeypatch, growing, page)
    assert page.wheels == wl.MAX_SCROLLS
