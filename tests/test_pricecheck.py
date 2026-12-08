"""The run job's per-store loop, with fake adapters (no browser, no live sites)."""
import json
import random

import pytest
from sqlalchemy import select

from arbiter.browser.pacing import Pacer
from arbiter.config import Browser
from arbiter.db.models import Observation, Option, Run
from arbiter.pricecheck import DebugSaver, check_store, size_warnings, summarize, StoreResult
from arbiter.runlock import AlreadyRunning, RunLock
from arbiter.runlog import RunLog
from arbiter.stores.base import Blocked, Offer, ParseError, SignedOut
from tests.conftest import D, add_pair, opt

FAST = Browser(page_delay_sec=[0, 0], burst_pause_sec=[0, 0])


class FakeAdapter:
    """script: item (product) id -> list of results (Offer or Exception), consumed per attempt."""

    def __init__(self, store, script):
        self.store = store
        self.page = None
        self.script = {k: list(v) for k, v in script.items()}
        self.calls = []

    def get_offer(self, option):
        self.calls.append(option.product_id)
        r = self.script[option.product_id].pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def offer(price="3.00", size="16 oz", **kw):
    return Offer("amazon", True, list_price=D(price), raw_size_text=size, **kw)


@pytest.fixture
def items(session):
    out = []
    for i in range(1, 6):
        out.append(add_pair(session, name=f"Item {i}", amazon_asin=f"B00EXAMPL{i}", walmart_item_id=str(i),
                            amazon_size=D(16), walmart_size=D(16), size_unit="oz"))
    return out


@pytest.fixture
def run_id(session):
    r = Run(trigger="manual")
    session.add(r)
    session.commit()
    return r.id


def go(session, run_id, adapter, items, cfg=FAST, deadline=float("inf"), clock=lambda: 0.0):
    pacer = Pacer(cfg, random.Random(1), sleep=lambda s: None)
    options = [opt(p, adapter.store) for p in items]
    return check_store(session, run_id, adapter, options, pacer, RunLog(None), DebugSaver(None), deadline, clock)


def obs(session, run_id):
    """Observations by item (product) id."""
    return {session.get(Option, o.option_id).product_id: o
            for o in session.scalars(select(Observation).where(Observation.run_id == run_id))}


def warnings_of(o):
    return json.loads(o.parse_warnings) if o.parse_warnings else []


def test_all_items_read(session, run_id, items):
    a = FakeAdapter("amazon", {i.id: [offer(sns_price=D("2.80"), coupon_type="pct", coupon_value=D("0.10"),
                                             coupon_applies_to_sns=True)] for i in items})
    r = go(session, run_id, a, items)
    assert (r.status, r.read, r.failed, r.skipped, r.pages) == ("ok", 5, 0, 0, 5)
    o = obs(session, run_id)[1]
    assert (o.available, o.list_price, o.sns_price, o.coupon_type, o.coupon_value, o.coupon_applies_to_sns) == \
        (True, D("3.00"), D("2.80"), "pct", D("0.10"), True)
    assert o.parse_warnings is None


def test_retry_once_then_success(session, run_id, items):
    a = FakeAdapter("amazon", {1: [ParseError("x"), offer()], **{i.id: [offer()] for i in items[1:]}})
    r = go(session, run_id, a, items)
    assert r.read == 5 and r.failed == 0 and r.pages == 6
    assert a.calls[:2] == [1, 1]


def test_retry_once_then_record_failure_and_continue(session, run_id, items):
    a = FakeAdapter("amazon", {1: [ParseError("no price"), TimeoutError("slow")], **{i.id: [offer()] for i in items[1:]}})
    r = go(session, run_id, a, items)
    assert (r.read, r.failed, r.status) == (4, 1, "ok")
    o = obs(session, run_id)[1]
    assert o.available is False and "parse failed: TimeoutError" in warnings_of(o)[0]


def test_blocked_stops_store_and_marks_rest(session, run_id, items):
    a = FakeAdapter("amazon", {1: [offer()], 2: [offer()], 3: [Blocked("captcha")], 4: [offer()], 5: [offer()]})
    r = go(session, run_id, a, items)
    assert r.status == "blocked" and r.read == 2 and r.skipped == 3
    assert a.calls == [1, 2, 3]  # never touched items 4 and 5
    o = obs(session, run_id)
    assert all(warnings_of(o[i]) == ["blocked"] and o[i].available is False for i in (3, 4, 5))


def test_signed_out_stops_store(session, run_id, items):
    a = FakeAdapter("amazon", {1: [SignedOut("hello, sign in")]})
    r = go(session, run_id, a, items)
    assert r.status == "signed_out" and r.skipped == 5 and a.calls == [1]


def test_page_cap(session, run_id, items):
    cfg = FAST.model_copy(update={"max_pages_per_store": 3})
    a = FakeAdapter("amazon", {1: [ParseError("x"), offer()], **{i.id: [offer()] for i in items[1:]}})
    r = go(session, run_id, a, items, cfg=cfg)
    assert r.status == "page_cap" and r.read == 2 and r.skipped == 3 and r.pages == 3


def test_timeout(session, run_id, items):
    t = iter([0, 0, 100, 100, 100])
    a = FakeAdapter("amazon", {i.id: [offer()] for i in items})
    r = go(session, run_id, a, items, deadline=50, clock=lambda: next(t))
    assert r.status == "timed_out" and r.read == 2 and r.skipped == 3


def test_unavailable_item(session, run_id, items):
    a = FakeAdapter("amazon", {1: [Offer("amazon", False)], **{i.id: [offer()] for i in items[1:]}})
    r = go(session, run_id, a, items)
    assert r.unavailable == 1 and r.read == 4 and obs(session, run_id)[1].available is False


def test_layout_drift_warning(session, run_id, items):
    bad = [ParseError("x"), ParseError("x")]
    a = FakeAdapter("amazon", {1: list(bad), 2: list(bad), 3: [offer()], 4: [offer()], 5: [offer()]})
    r = go(session, run_id, a, items)
    assert r.failed == 2
    assert any("layout may have changed" in w for w in r.warnings)  # 2/5 = 40% > 30%


def test_size_warnings(items):
    a, w = opt(items[0], "amazon"), opt(items[0], "walmart")  # 16 oz both stores
    assert size_warnings(a, "16 oz") == []
    assert size_warnings(a, "1 lb") == []
    assert "differs from catalog" in size_warnings(a, "32 oz")[0]
    assert "unit fl_oz differs" in size_warnings(w, "16 fl oz")[0]
    assert "not understood" in size_warnings(a, "Family size")[0]
    assert size_warnings(a, None) == ["size not shown on page"]


def test_size_mismatch_is_recorded(session, run_id, items):
    a = FakeAdapter("amazon", {1: [offer(size="Peanut Butter, 28 oz Jar")], **{i.id: [offer()] for i in items[1:]}})
    go(session, run_id, a, items)
    assert "page size 28.0000 oz differs from catalog 16" in warnings_of(obs(session, run_id)[1])[0]


def test_summarize():
    assert summarize([StoreResult("amazon"), StoreResult("walmart")]) == ("completed", None)
    status, msg = summarize([StoreResult("amazon"), StoreResult("walmart", status="blocked", failed=1)])
    assert status == "partial"
    assert "Walmart blocked by a bot check" in msg and "1 item(s) failed" in msg
    assert summarize([StoreResult("amazon", status="timed_out")])[0] == "timed_out"


def test_run_lock_is_exclusive(tmp_path):
    lock = tmp_path / "run.lock"
    with RunLock(lock):
        with pytest.raises(AlreadyRunning):
            with RunLock(lock):
                pass
    with RunLock(lock):  # released after exit
        pass
