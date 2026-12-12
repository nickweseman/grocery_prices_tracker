"""Amazon same-day delivery slots (approved 2026-12-12): the timed one-page check, what list
exports record, and the Slots page. Pages are synthetic and loaded in headless Edge, network off."""
from contextlib import contextmanager
from datetime import timedelta

import pytest
from sqlalchemy import select

from arbiter.db.models import SlotCheck, utcnow
from arbiter.slots import (
    BLOCKED, ERROR, EXPRESS, FEE, FULL, OPEN, OPEN_NEXT, UNKNOWN, previous_slot_state, toast_text, by_day, by_hour, check_slots, classify_delivery, export_state,
    probe_option, record_export,
)
from arbiter.stores.amazon_file import parse_amazon_list_file
from arbiter.stores.base import load_selectors
from tests.conftest import D, FIXTURES, add_pair

SEL = load_selectors()
UNDELIVERABLE = SEL["amazon"]["undeliverable_text"]
HEADER = "ASIN\tProduct Name\tPrice\tSize\tDelivery\tCoupon\tAvailability"


def test_classify_delivery():
    assert classify_delivery("This item cannot be shipped to your selected delivery location.", UNDELIVERABLE) == FULL
    assert classify_delivery("$4.99 delivery Today 2 PM - 5 PM", UNDELIVERABLE) == FEE
    assert classify_delivery("FREE delivery Today 10 AM - 12 PM", UNDELIVERABLE) == OPEN
    assert classify_delivery("FREE delivery Tomorrow 6 AM - 8 AM", UNDELIVERABLE) == OPEN_NEXT
    assert classify_delivery("$9.95 delivery Tomorrow 6 AM - 8 AM", UNDELIVERABLE) == FEE
    assert classify_delivery("$0.00 delivery Today", UNDELIVERABLE) == OPEN
    assert classify_delivery(None, UNDELIVERABLE) == UNKNOWN
    # 2026-12-12 11:08, strawberries: Amazon's 30-minute delivery, which says nothing about the slots
    assert classify_delivery("Arrives in 18 minutes - FREE delivery on orders over $25", UNDELIVERABLE) == EXPRESS


@pytest.fixture
def produce(session):
    other = add_pair(session, name="Crackers", amazon_asin="B00CRACKER", walmart_item_id="9", category="Pantry")
    potatoes = add_pair(session, name="Sweet Potatoes", amazon_asin="B00POTATO1", walmart_item_id="8",
                        category="Produce")
    return potatoes, other


def test_probe_option(session, settings, produce):
    assert probe_option(session, settings).listing_id == "B00POTATO1"
    s2 = settings.model_copy(update={"slots": settings.slots.model_copy(update={"probe_asin": "B00CRACKER"})})
    assert probe_option(session, s2).listing_id == "B00CRACKER"


# ---- the one-page check ----------------------------------------------------------------

@pytest.fixture(scope="module")
def browser():
    pw_mod = pytest.importorskip("playwright.sync_api")
    with pw_mod.sync_playwright() as pw:
        try:
            b = pw.chromium.launch(channel="msedge", headless=True)
        except Exception as e:
            pytest.skip(f"Edge not available: {e}")
        yield b
        b.close()


def fake_browser(browser, html):
    """Stands in for open_profile: a headless page that shows `html` for any URL."""
    loads = []

    @contextmanager
    def open_browser(cfg):
        ctx = browser.new_context(java_script_enabled=False)
        ctx.route("**/*", lambda route: route.abort())
        try:
            yield ctx
        finally:
            ctx.close()

    def load_page(page, url, sel, rng):
        loads.append(url)
        page.set_content(html)

    return open_browser, load_page, loads


CANNOT_SHIP = (FIXTURES / "synthetic" / "amazon_cannot_ship.html").read_text(encoding="utf-8")


def test_check_records_full(session, settings, produce, browser, tmp_path):
    open_browser, load_page, loads = fake_browser(browser, CANNOT_SHIP)
    res = check_slots(session, settings, SEL, tmp_path, open_browser=open_browser, load_page=load_page)
    c = res.check
    assert c.state == FULL and c.source == "check" and c.asin == "B00POTATO1" and "cannot be shipped" in c.detail
    assert loads == ["https://www.amazon.com/dp/B00POTATO1"] or loads[0].endswith("B00POTATO1")
    saved = list((tmp_path / "debug" / "slots").rglob("*-full.html"))
    assert len(saved) == 1


def test_check_records_open_and_fee(session, settings, produce, browser, tmp_path):
    for text, state in (("FREE delivery Today 10 AM - 12 PM", OPEN), ("$4.99 delivery in 3 hours", FEE)):
        html = CANNOT_SHIP.replace(
            "This item cannot be shipped to your selected delivery\n  location. Please choose a different delivery location.",
            text)
        open_browser, load_page, _ = fake_browser(browser, html)
        assert check_slots(session, settings, SEL, tmp_path, open_browser=open_browser,
                           load_page=load_page).check.state == state


def test_bot_check_does_not_stop_later_checks(session, settings, produce, browser, tmp_path):
    captcha = "<html><body><form action='/checkpoint/validate'>I am human</form></body></html>"
    open_browser, load_page, loads = fake_browser(browser, captcha)
    assert check_slots(session, settings, SEL, tmp_path, open_browser=open_browser,
                       load_page=load_page).check.state == BLOCKED
    open_browser, load_page, loads = fake_browser(browser, CANNOT_SHIP)
    res = check_slots(session, settings, SEL, tmp_path, open_browser=open_browser, load_page=load_page)
    assert res.check.state == FULL and len(loads) == 1


def test_a_failed_page_is_recorded(session, settings, produce, browser, tmp_path):
    open_browser, _, _ = fake_browser(browser, "")

    def broken(page, url, sel, rng):
        raise TimeoutError("navigation timed out")

    c = check_slots(session, settings, SEL, tmp_path, open_browser=open_browser, load_page=broken).check
    assert c.state == ERROR and "navigation timed out" in c.detail


# ---- what an export records ------------------------------------------------------------

def _export(rows):
    return parse_amazon_list_file(HEADER + "\n" + "\n".join(
        f"{a}\tItem\t{p}\t—\t{d}\t—\t—" for a, p, d in rows) + "\n")


def test_export_state():
    normal = [(f"B00EXAMPL{i}", "$2.00", "—") for i in range(1, 6)]
    assert export_state(_export(normal))[0] == OPEN
    one_charge = normal[:4] + [("B00EXAMPL5", "$6.49", "$9.95 delivery Tomorrow 6 AM - 8 AM")]
    assert export_state(_export(one_charge)) == (FULL, "1 of 5 items show a delivery charge of their own")
    fee = [(f"B00EXAMPL{i}", "$2.00", "$4.99 delivery in 3 hours") for i in range(1, 6)]
    assert export_state(_export(fee))[0] == FEE


def test_record_export_warns_when_slots_look_gone(session):
    read = _export([("B00EXAMPL1", "$2.00", "—"), ("B00EXAMPL2", "$6.49", "$9.95 delivery Tomorrow 6 AM")])
    record_export(session, read)
    session.commit()
    [c] = session.scalars(select(SlotCheck)).all()
    assert c.source == "export" and c.state == FULL
    assert read.warnings[-1].startswith("Amazon same-day slots looked full when this list was exported")


# ---- views ------------------------------------------------------------------------------

def test_by_day_and_by_hour(session):
    now = utcnow()
    for hours_ago, state, source in ((30, OPEN, "check"), (26, FULL, "check"), (6, OPEN, "check"),
                                     (5, BLOCKED, "check"), (4, OPEN, "export")):
        session.add(SlotCheck(checked_at=now - timedelta(hours=hours_ago), state=state, source=source))
    session.commit()
    checks = session.scalars(select(SlotCheck).order_by(SlotCheck.checked_at)).all()
    days = by_day(checks)
    assert sum(len(m) for _, m in days) == 5 and days[0][0] >= days[-1][0]
    hours = dict(by_hour(checks))
    assert sum(c[OPEN] for c in hours.values()) == 3 and sum(c[FULL] for c in hours.values()) == 1


def test_slots_page(db_path, tmp_path, session):
    from fastapi.testclient import TestClient

    from arbiter.web.app import create_app

    session.add(SlotCheck(state=FULL, source="check", asin="B00POTATO1", detail="cannot be shipped"))
    session.commit()
    app = create_app(db_path, tmp_path / "none.yaml", tmp_path, launcher=lambda *a, **k: None, selectors=SEL)
    html = TestClient(app, base_url="http://127.0.0.1:8765").get("/slots").text
    assert "Amazon delivery slots" in html and "Full" in html and 'href="/slots"' in html


def test_toasts_only_when_the_slots_change(session):
    def add(state, detail=None):
        c = SlotCheck(source="check", state=state, detail=detail)
        session.add(c)
        session.commit()
        return toast_text(c, previous_slot_state(session, c))

    assert add(OPEN) == ("Free slots available",
                         "Amazon same-day delivery is free now: a good time to export your Amazon List.")
    assert add(OPEN) is None                       # unchanged
    assert add(BLOCKED, "bot challenge") is None   # not a slot state, and skipped as "previous"
    assert add(EXPRESS, "Arrives in 18 minutes") is None
    assert add(OPEN) is None                       # still the same as the last slot state
    title, body = add(FEE, "$4.99 delivery in 3 hours")
    assert title == "$4.99 slots only" and "$4.99 delivery in 3 hours" in body
    assert add(FULL, "cannot be shipped")[0] == "No slots available"
    title, body = add(OPEN_NEXT, "FREE delivery Tomorrow 6 AM - 8 AM")
    assert title == "Free slots available (next day)" and "Tomorrow 6 AM - 8 AM" in body
    # Exports do not count as the previous state of a timed check.
    session.add(SlotCheck(source="export", state=OPEN))
    session.commit()
    assert add(OPEN_NEXT) is None
