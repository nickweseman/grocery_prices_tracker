"""Walmart prices from the list file the user's bookmarklet exports (no browser)."""
from datetime import date

import pytest
from sqlalchemy import select

from arbiter.db.models import Evaluation, Observation, Run
from arbiter.items import ItemIn, add_item
from arbiter.pricecheck import run_price_check
from arbiter.stores.base import ParseError
from arbiter.stores.walmart_file import file_date, parse_walmart_list_file
from tests.conftest import D, FIXTURES

REAL = FIXTURES / "Walmart-List-2026-12-07.tsv"
TODAY = date(2026, 12, 7)
HEADER = "Walmart ID\tProduct Name\tPrice\tStock Status\tWalmart Cash\n"


def real():
    return parse_walmart_list_file(REAL.read_text(encoding="utf-8-sig"), REAL.name, today=TODAY)


def test_real_export_reads_every_line():
    r = real()
    assert len(r.offers) == 63 and r.line_item_count == 63 and r.warnings == []
    o = r.offers["10543665"]
    assert (o.available, o.list_price, o.walmart_cash) == (True, D("3.96"), None)
    assert o.raw_size_text == "Great Value Whole Red Raspberries, 12 oz (Frozen)"


def test_real_export_out_of_stock_and_missing_price():
    r = real()
    berries = r.offers["22660282"]
    assert berries.available is False and berries.list_price == D("11.12")
    assert "out of stock on the Walmart list" in berries.warnings
    soda = r.offers["20854244"]
    assert soda.available is False and soda.list_price is None
    assert any("no price" in w for w in soda.warnings) and any("stock status not understood" in w for w in soda.warnings)


def test_multi_buy_walmart_cash_is_not_applied():
    o = real().offers["357578452"]
    assert o.available and o.walmart_cash is None
    assert any("not applied (needs buying 2)" in w for w in o.warnings)


def test_plain_walmart_cash_is_applied():
    r = parse_walmart_list_file(HEADER + "111\tMilk, 128 fl oz\t$4.00\tIn Stock\t$0.50\n")
    assert r.offers["111"].walmart_cash == D("0.50") and r.offers["111"].warnings == []


def test_old_file_and_bad_lines_are_warned():
    text = HEADER + "111\tMilk\t$4.00\tIn Stock\t—\nTotal\t\t\t\t\n111\tMilk again\t$5.00\tIn Stock\t—\n"
    r = parse_walmart_list_file(text, "Walmart-List-2026-12-05.tsv", today=TODAY)
    assert r.offers["111"].list_price == D("4.00")
    joined = " | ".join(r.warnings)
    assert "more than once" in joined and "without a Walmart ID" in joined and "dated 2026-12-05" in joined
    assert file_date("Walmart-List-2026-12-07.tsv") == TODAY and file_date("list.tsv") is None
    assert file_date("Walmart-List-2026-12-07_18-32-05.tsv") == TODAY


@pytest.mark.parametrize("text", ["", "Name\tPrice\nMilk\t$4\n", HEADER])
def test_not_a_list_export(text):
    with pytest.raises(ParseError):
        parse_walmart_list_file(text)


def test_walmart_only_run_from_file_opens_no_browser(session, settings, tmp_path, monkeypatch):
    import arbiter.browser.profile as profile

    def no_browser(*a, **k):
        raise AssertionError("a Walmart run from a file must not open the browser")
    monkeypatch.setattr(profile, "open_profile", no_browser)
    raspberries = add_item(session, ItemIn(name="Raspberries", amazon_asin="B00EXAMPL1", walmart_item_id="10543665",
                                           amazon_size=D(12), walmart_size=D(12), size_unit="oz"))
    gone = add_item(session, ItemIn(name="Not listed", amazon_asin="B00EXAMPL2", walmart_item_id="999",
                                    amazon_size=D(1), walmart_size=D(1), size_unit="oz"))
    res = run_price_check(session, settings, {}, stores=["walmart"], data_dir=tmp_path,
                          walmart_list=real(), walmart_source=REAL.name)
    assert res.status == "completed" and res.stores[0].read == 1 and res.stores[0].failed == 1
    obs = {o.item_id: o for o in session.scalars(select(Observation).where(Observation.run_id == res.run_id))}
    assert obs[raspberries.id].list_price == D("3.96") and obs[raspberries.id].parse_warnings is None
    assert "not on the Walmart list" in obs[gone.id].parse_warnings
    assert session.get(Run, res.run_id).finished_at is not None
    assert session.scalars(select(Evaluation).where(Evaluation.run_id == res.run_id)).first() is not None
