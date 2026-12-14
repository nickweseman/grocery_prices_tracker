"""Amazon prices from the user's Amazon List export (approved 2026-12-12): the file, the S&S
carry-over, runs started by an export, and the bookmarklet itself."""
import json
from decimal import Decimal
import time
from datetime import date, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from arbiter.attach import (
    AttachError, attach_export, export_events, export_store, is_waiting, start_export_run, waiting_for,
)
from arbiter.db.models import Observation, Run, utcnow
from arbiter.pricecheck import SNS_NOTE, carry_sns
from arbiter.stores.amazon_file import delivery_charge, parse_amazon_list_file, parse_list_coupon
from arbiter.stores.base import ParseError
from tests.conftest import D, FIXTURES, opt
from tests.test_attach import GOOD, items, save_export, walmart_obs, watcher_env  # noqa: F401 (fixtures)

TODAY = date.today().isoformat()
HEADER = "ASIN\tProduct Name\tPrice\tSize\tDelivery\tCoupon\tAvailability"


def amazon_text(rows):
    """rows: (asin, price, delivery, coupon, availability); '—' for none."""
    lines = [HEADER] + [f"{a}\tItem {a}\t{p}\t—\t{d}\t{c}\t{v}" for a, p, d, c, v in rows]
    return "\r\n".join(lines) + "\r\n"


AMAZON = amazon_text([("B00EXAMPL1", "$4.00", "—", "—", "—"), ("B00EXAMPL2", "$3.00", "—", "—", "—")])


# ---- the file ------------------------------------------------------------------------

def test_parse_reads_price_coupon_and_size():
    text = HEADER + "\nB00EXAMPL1\tMilk\t$2.88\tSize : 128 Fl Oz\t—\tExtra 10% off when you subscribe\t—\n"
    read = parse_amazon_list_file(text, f"Amazon-List-{TODAY}_06-05-00.tsv")
    o = read.offers["B00EXAMPL1"]
    assert o.available and o.list_price == D("2.88") and o.raw_size_text == "128 Fl Oz"
    assert (o.coupon_type, o.coupon_value, o.coupon_applies_to_sns, o.coupon_applies_to_cart) == ("pct", D("0.1"), True, False)
    assert read.warnings == []


def test_list_coupons():
    assert parse_list_coupon("Save 15%") == ("pct", D("0.15"), False, True)
    assert parse_list_coupon("Save $1.00 with coupon") == ("amount", D("1.00"), False, True)
    assert parse_list_coupon("Coupon available") is None


def test_delivery_charge_means_unavailable():
    rows = [("B00EXAMPL1", "$6.49", "$9.95 delivery Tomorrow 6 AM - 8 AM. Order within 15 hrs", "—", "—")]
    rows += [(f"B00EXAMPL{i}", "$1.00", "—", "—", "—") for i in range(2, 6)]
    read = parse_amazon_list_file(amazon_text(rows))
    o = read.offers["B00EXAMPL1"]
    assert not o.available and o.list_price == D("6.49")
    assert o.warnings == ["Amazon list shows $9.95 delivery: counted as not available today"]
    assert all(read.offers[f"B00EXAMPL{i}"].available for i in range(2, 6))


def test_store_wide_delivery_fee_marks_nothing():
    # 2026-12-11: $4.99 delivery on every grocery item is a fee, not undeliverable offers.
    rows = [(f"B00EXAMPL{i}", "$2.00", "$4.99 delivery in 3 hours", "—", "—") for i in range(1, 5)]
    rows.append(("B00EXAMPL5", "$2.00", "—", "—", "—"))
    read = parse_amazon_list_file(amazon_text(rows))
    assert all(o.available for o in read.offers.values())
    assert read.warnings == ["Amazon list showed a delivery charge on 4 of 5 items, which looks like a store-wide "
                             "delivery fee; those items were not marked unavailable"]


def test_unavailable_and_missing_price():
    read = parse_amazon_list_file(amazon_text([
        ("B00EXAMPL1", "—", "—", "—", "Currently unavailable."),
        ("B00EXAMPL2", "—", "—", "—", "—"),
    ]))
    a, b = read.offers["B00EXAMPL1"], read.offers["B00EXAMPL2"]
    assert not a.available and a.warnings == ["Amazon list: Currently unavailable."]
    assert not b.available and b.warnings == ["no price in the Amazon list file (blank)"]


def test_not_an_amazon_export():
    with pytest.raises(ParseError, match="ASIN and Price"):
        parse_amazon_list_file("Walmart ID\tPrice\n111\t$1.00\n")
    with pytest.raises(ParseError, match="no items"):
        parse_amazon_list_file(HEADER + "\nnot-an-asin\tx\t$1\n")


def test_old_file_is_noted():
    read = parse_amazon_list_file(AMAZON, "Amazon-List-2026-01-02_06-00-00.tsv", today=date(2026, 1, 5))
    assert read.warnings == ["Amazon prices come from a list file dated 2026-01-02, not today"]


def test_export_store():
    assert export_store("Amazon-List-2026-12-12_06-00-00.tsv") == "amazon"
    assert export_store("Walmart-List-2026-12-12.tsv") == "walmart"
    assert export_store("upload.tsv", AMAZON) == "amazon"
    assert export_store("upload.tsv", GOOD) == "walmart"
    assert export_store("notes.txt", "hello") is None


# ---- S&S carried from the last product-page read --------------------------------------

def _run_with(session, obs_rows, days_ago=0, trigger="schedule"):
    run = Run(trigger=trigger, status="completed", started_at=utcnow() - timedelta(days=days_ago))
    session.add(run)
    session.commit()
    for o in obs_rows:
        o.run_id = run.id
        o.scraped_at = utcnow() - timedelta(days=days_ago)
        session.add(o)
    session.commit()
    return run


def test_carry_sns_applies_the_discount_rate(session, items):
    milk, eggs = items
    a = opt(milk, "amazon")
    _run_with(session, [Observation(option_id=a.id, store="amazon", available=True, list_price=D("8.39"),
                                    sns_price=D("7.97"))], days_ago=2)
    run = _run_with(session, [Observation(option_id=a.id, store="amazon", available=True, list_price=D("9.00"))])
    assert carry_sns(session, run.id, days=30) == 1
    o = session.scalars(select(Observation).where(Observation.run_id == run.id)).one()
    assert o.sns_price == D("8.55")  # 5% off 9.00
    [note] = json.loads(o.parse_warnings)
    assert note.startswith(f"{SNS_NOTE}: 5% off, as on the ") and note.endswith(" product page")


def test_carry_sns_skips_old_reads_and_other_carries(session, items):
    milk, eggs = items
    a = opt(milk, "amazon")
    _run_with(session, [Observation(option_id=a.id, store="amazon", available=True, list_price=D("8.39"),
                                    sns_price=D("7.97"))], days_ago=40)
    # A carried price is never a source for the next carry.
    _run_with(session, [Observation(option_id=a.id, store="amazon", available=True, list_price=D("8.39"),
                                    sns_price=D("7.00"), parse_warnings=json.dumps([f"{SNS_NOTE}: x"]))], days_ago=1)
    run = _run_with(session, [Observation(option_id=a.id, store="amazon", available=True, list_price=D("9.00"))])
    assert carry_sns(session, run.id, days=30) == 0


# ---- runs started by an export, and the other store added -----------------------------

def test_amazon_export_starts_a_run_that_waits_for_walmart(session, settings, items, tmp_path):
    res = start_export_run(session, settings, "amazon", AMAZON, f"Amazon-List-{TODAY}_06-05-00.tsv", tmp_path)
    run = session.get(Run, res.run_id)
    assert run.trigger == "export" and run.status == "completed" and res.walmart.read == 2
    assert waiting_for(session, run) == "walmart" and is_waiting(session, run)
    [ev] = export_events(tmp_path, run.id)
    assert ev["store"] == "amazon" and ev["kind"] == "attached" and ev["started_run"] is True
    attach_export(session, settings, run.id, "walmart", GOOD, f"Walmart-List-{TODAY}_06-10-00.tsv", tmp_path)
    assert waiting_for(session, run) is None and len(walmart_obs(session, run.id)) == 2


def test_walmart_export_first_then_amazon(session, settings, items, tmp_path):
    res = start_export_run(session, settings, "walmart", GOOD, f"Walmart-List-{TODAY}_06-05-00.tsv", tmp_path)
    run = session.get(Run, res.run_id)
    assert waiting_for(session, run) == "amazon" and not is_waiting(session, run)
    attach_export(session, settings, run.id, "amazon", AMAZON, f"Amazon-List-{TODAY}_06-10-00.tsv", tmp_path)
    prices = {o.list_price for o in session.scalars(select(Observation).where(
        Observation.run_id == run.id, Observation.store == "amazon"))}
    assert prices == {D("4.00"), D("3.00")} and waiting_for(session, run) is None
    with pytest.raises(AttachError, match="already has Amazon prices"):
        attach_export(session, settings, run.id, "amazon", AMAZON, "Amazon-List-again.tsv", tmp_path)


def test_list_item_missing_from_the_amazon_list(session, settings, items, tmp_path):
    one = amazon_text([("B00EXAMPL1", "$4.00", "—", "—", "—")])
    res = start_export_run(session, settings, "amazon", one, "Amazon-List-x.tsv", tmp_path)
    obs = session.scalars(select(Observation).where(Observation.run_id == res.run_id,
                                                    Observation.store == "amazon")).all()
    missing = [o for o in obs if not o.available]
    assert len(missing) == 1 and json.loads(missing[0].parse_warnings) == [
        "not on the Amazon list: add it to the Arbiter list on amazon.com"]
    assert "1 tracked Amazon listing(s) are not on the Amazon list" in res.warnings


def test_pickup_amazon_export_starts_run_then_walmart_joins(session, items, tmp_path, watcher_env):
    w, downloads, toasts = watcher_env
    save_export(downloads, f"Amazon-List-{TODAY}_06-05-00.tsv", text=AMAZON)
    [line] = w.poll_once()
    assert line.startswith(f"Amazon-List-{TODAY}_06-05-00.tsv: started run ") and toasts == []
    run_id = int(line.rsplit(" ", 1)[1])
    time.sleep(0.05)
    save_export(downloads, f"Walmart-List-{TODAY}_06-10-00.tsv")
    assert w.poll_once() == [f"Walmart-List-{TODAY}_06-10-00.tsv: added to run {run_id}"]
    assert len(toasts) == 1
    # A second Amazon export the same day starts a new run with this morning's Walmart prices
    # copied in; after a restart nothing repeats.
    time.sleep(0.05)
    save_export(downloads, f"Amazon-List-{TODAY}_09-00-00.tsv", text=AMAZON)
    [line] = w.poll_once()
    assert line.endswith(f"(Walmart copied from run {run_id})") and len(toasts) == 2
    new = session.get(Run, int(line.split("started run ")[1].split(" ")[0]))
    assert waiting_for(session, new) is None and len(walmart_obs(session, new.id)) == 2
    w.handled.clear()
    assert w.poll_once() == []
    assert len(session.scalars(select(Run)).all()) == 2


def test_pickup_ignores_an_amazon_export_from_another_day(session, items, tmp_path, watcher_env):
    w, downloads, toasts = watcher_env
    save_export(downloads, "Amazon-List-2026-01-01_06-00-00.tsv", text=AMAZON, mtime=time.time() - 3 * 86400)
    assert w.poll_once() == [] and session.scalars(select(Run)).all() == []


# ---- the product page: same-day slots full ---------------------------------------------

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


def test_cannot_ship_is_not_available(browser):
    from arbiter.stores.amazon import parse_amazon
    from arbiter.stores.base import load_selectors

    ctx = browser.new_context(java_script_enabled=False)
    ctx.route("**/*", lambda route: route.abort())
    page = ctx.new_page()
    page.set_content((FIXTURES / "synthetic" / "amazon_cannot_ship.html").read_text(encoding="utf-8"))
    offer = parse_amazon(page, load_selectors()["amazon"])
    assert not offer.available and offer.list_price == D("2.88")
    assert offer.warnings == ["Amazon says it cannot deliver this item now (same-day slots full)"]
    ctx.close()


def test_bookmarklet_exports_the_list(browser, tmp_path):
    src = (Path(__file__).resolve().parents[1] / "bookmarklet" / "export_amazon_list_bookmarklet.js").read_text(
        encoding="utf-8").replace("location.pathname", '"/hz/wishlist/ls/TEST"')  # the page is not on amazon.com
    ctx = browser.new_context(accept_downloads=True)
    ctx.route("**/*", lambda route: route.abort())
    page = ctx.new_page()
    alerts = []
    page.on("dialog", lambda d: (alerts.append(d.message), d.accept()))
    page.set_content((FIXTURES / "synthetic" / "amazon_list.html").read_text(encoding="utf-8"))
    with page.expect_download() as dl:
        page.evaluate(src)
    path = tmp_path / dl.value.suggested_filename
    dl.value.save_as(path)
    page.wait_for_timeout(200)
    ctx.close()
    assert path.name.startswith(f"Amazon-List-{TODAY}_")
    assert alerts == ["Exported 4 items.\nPrices missing: 1\nWith a delivery charge: 1\nUnavailable: 1"]
    read = parse_amazon_list_file(path.read_text(encoding="utf-8"), path.name)
    milk, eggs, crackers, old = (read.offers[f"B00EXAMPL{i}"] for i in range(1, 5))
    assert milk.available and milk.list_price == D("2.88") and milk.raw_size_text == "128 Fl Oz"
    assert not eggs.available and eggs.list_price == D("6.49")
    assert crackers.coupon_type == "pct" and crackers.coupon_applies_to_cart is False
    assert not old.available and old.warnings == ["Amazon list: Currently unavailable."]


def test_amazon_export_after_a_blocked_morning_run_starts_its_own_run(session, items, tmp_path, watcher_env):
    # 2026-12-12: the 6:00 AM read was blocked (run 16); the 11:21 export was turned away as
    # "run 16 already has Amazon prices". A store a bot check stopped has no prices.
    from arbiter.db.models import Observation as Obs
    from tests.test_attach import amazon_run

    w, downloads, toasts = watcher_env
    blocked = amazon_run(session, items, tmp_path, minutes_ago=300, status="partial")
    for o in session.scalars(select(Obs).where(Obs.run_id == blocked.id)):
        o.available, o.list_price, o.parse_warnings = False, None, json.dumps(["blocked"])
    session.commit()
    assert waiting_for(session, blocked) is None
    save_export(downloads, f"Amazon-List-{TODAY}_11-21-52.tsv", text=AMAZON)
    [line] = w.poll_once()
    assert line.startswith(f"Amazon-List-{TODAY}_11-21-52.tsv: started run ")
    new = session.get(Run, int(line.rsplit(" ", 1)[1]))
    assert new.id != blocked.id and waiting_for(session, new) == "walmart"


def test_delivery_charge_ignores_paid_alternative_after_free_window():
    assert delivery_charge("$9.95 delivery Tomorrow 6 AM - 8 AM") == Decimal("9.95")
    assert delivery_charge("FREE delivery Overnight 7 AM - 10 AM") is None
    assert delivery_charge("$0.00 delivery Today") is None
    assert delivery_charge(None) is None
    assert delivery_charge("FREE delivery Today 11 AM - 2 PM on qualifying orders over $25 "
                           "Or $4.99 delivery in 3 hours") is None
