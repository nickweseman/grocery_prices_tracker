"""Automated Amazon List export: offline Playwright extraction, TSV round-trip, error/block handling, and CLI."""
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal

import pytest

from arbiter.amazon_export import BLOCKED, ERROR, OK, SIGNED_OUT, ExportResult, export_amazon_list, format_tsv
from arbiter.config import Settings
from arbiter.stores.amazon_file import parse_amazon_list_file
from arbiter.stores.base import load_selectors

SEL = load_selectors()

LIST_HTML = """<!doctype html>
<html><body>
  <div id="nav-link-accountList-nav-line-1">Hello, Shopper</div>
  <ul id="g-items">
    <li data-itemid="I1" data-reposition-action-params="ASIN:B079M54HW4|itemId:I1" data-price="2.88">
      <a id="itemName_I1" title="Sweet Potatoes (Orange Flesh), 3 lb" href="/dp/B079M54HW4">Sweet Potatoes</a>
      <span id="twisterText">48 Ounce</span>
      <span class="wl-grocery-item-delivery-message">FREE delivery Today 9 AM - 12 PM</span>
    </li>
    <li data-itemid="I1DUP" data-reposition-action-params="ASIN:B079M54HW4|itemId:I1DUP" data-price="9.99">
      <a id="itemName_I1DUP" title="Duplicate Sweet Potatoes" href="/dp/B079M54HW4">Duplicate</a>
    </li>
    <li data-itemid="I2" data-price="0">
      <a id="itemName_I2" href="/dp/B00BERRIES">Organic Berries</a>
      <span id="itemPrice_I2"><span class="a-offscreen">$5.99</span></span>
      <span class="wl-item-delivery-badge">$9.95 delivery Tomorrow 6 AM - 8 AM</span>
      <div><a id="coupon-message_I2">Save 15%</a> with coupon</div>
    </li>
    <li data-itemid="I3" data-reposition-action-params="ASIN:B00UNAVAIL|itemId:I3">
      <a id="itemName_I3" href="/dp/B00UNAVAIL">Out of Stock Milk</a>
      <span>Currently unavailable. We don't know when or if this item will be back in stock.</span>
    </li>
  </ul>
  <div id="endOfListMarker">End of list</div>
</body></html>
"""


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


def fake_browser(browser, html: str):
    loads = []

    @contextmanager
    def open_browser(cfg):
        ctx = browser.new_context(java_script_enabled=True)
        ctx.route("**/*", lambda route: route.abort())
        try:
            yield ctx
        finally:
            ctx.close()

    def load_page(page, url, rng):
        loads.append(url)
        page.set_content(html)

    return open_browser, load_page, loads


def _settings():
    return Settings.model_validate({"amazon": {"list_url": "https://www.amazon.com/hz/wishlist/ls/34INCZ1HCAGON"}})


def test_export_extracts_items_and_writes_parseable_tsv(browser, tmp_path):
    open_browser, load_page, loads = fake_browser(browser, LIST_HTML)
    out_dir = tmp_path / "downloads"
    fixed_now = datetime(2026, 12, 17, 7, 5, 12)
    res = export_amazon_list(
        _settings(), SEL, tmp_path / "data",
        out_dir=out_dir, open_browser=open_browser, load_page=load_page, now=fixed_now, scroll_pause_ms=10,
    )
    assert res.status == OK
    assert res.item_count == 3
    assert res.missing_price == 1
    assert res.with_fee == 1
    assert res.unavailable == 1
    assert res.path == out_dir / "Amazon-List-2026-12-17_07-05-12.tsv"
    assert loads == ["https://www.amazon.com/hz/wishlist/ls/34INCZ1HCAGON"]

    text = res.path.read_text(encoding="utf-8")
    parsed = parse_amazon_list_file(text, res.path.name, today=fixed_now.date())
    assert set(parsed.offers) == {"B079M54HW4", "B00BERRIES", "B00UNAVAIL"}
    assert parsed.offers["B079M54HW4"].list_price == Decimal("2.88")
    assert parsed.offers["B079M54HW4"].available is True
    assert parsed.offers["B079M54HW4"].raw_size_text == "48 Ounce"
    assert parsed.offers["B00BERRIES"].list_price == Decimal("5.99")
    assert parsed.offers["B00BERRIES"].coupon_type == "pct"
    assert parsed.offers["B00BERRIES"].coupon_value == Decimal("0.15")
    assert parsed.offers["B00BERRIES"].available is False  # $9.95 delivery charge -> unavailable
    assert parsed.offers["B00UNAVAIL"].available is False


def test_export_incomplete_list_writes_no_file_and_saves_debug(browser, tmp_path):
    incomplete = LIST_HTML.replace('<div id="endOfListMarker">End of list</div>', "")
    open_browser, load_page, _ = fake_browser(browser, incomplete)
    out_dir = tmp_path / "downloads"
    res = export_amazon_list(
        _settings(), SEL, tmp_path / "data",
        out_dir=out_dir, open_browser=open_browser, load_page=load_page, scroll_pause_ms=1,
    )
    assert res.status == ERROR and "End of list" in (res.detail or "")
    assert res.path is None
    assert not out_dir.exists() or not list(out_dir.glob("Amazon-List-*.tsv"))
    assert len(list((tmp_path / "data" / "debug" / "amazon-export").rglob("*-incomplete.html"))) == 1


def test_export_blocked_and_signed_out(browser, tmp_path):
    captcha = "<html><body><form action='/checkpoint/validate'>I am human</form></body></html>"
    open_browser, load_page, _ = fake_browser(browser, captcha)
    res = export_amazon_list(
        _settings(), SEL, tmp_path / "data",
        out_dir=tmp_path / "dl", open_browser=open_browser, load_page=load_page, scroll_pause_ms=1,
    )
    assert res.status == BLOCKED and res.path is None
    assert len(list((tmp_path / "data" / "debug" / "amazon-export").rglob("*-blocked.html"))) == 1

    signed_out = "<html><body><div id='nav-link-accountList-nav-line-1'>Hello, sign in</div></body></html>"
    open_browser, load_page, _ = fake_browser(browser, signed_out)
    res2 = export_amazon_list(
        _settings(), SEL, tmp_path / "data",
        out_dir=tmp_path / "dl", open_browser=open_browser, load_page=load_page, scroll_pause_ms=1,
    )
    assert res2.status == SIGNED_OUT and res2.path is None
    assert len(list((tmp_path / "data" / "debug" / "amazon-export").rglob("*-signed_out.html"))) == 1


def test_format_tsv_escapes_tabs_and_uses_em_dash():
    tsv = format_tsv([{"asin": "B079M54HW4", "name": "Sweet\tPotatoes\nFresh", "price": "$2.88"}])
    lines = tsv.split("\r\n")
    assert lines[0] == "ASIN\tProduct Name\tPrice\tSize\tDelivery\tCoupon\tAvailability"
    assert lines[1] == "B079M54HW4\tSweet Potatoes Fresh\t$2.88\t—\t—\t—\t—"


def test_cli_export_amazon_success_and_signed_out_toast(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    import arbiter.amazon_export as ae
    import arbiter.cli as cli
    import arbiter.notify as notify

    cfg = tmp_path / "config.yaml"
    cfg.write_text('amazon:\n  list_url: "https://www.amazon.com/hz/wishlist/ls/34INCZ1HCAGON"\n')
    monkeypatch.setattr("arbiter.runlock.DEFAULT_LOCK", tmp_path / "run.lock")

    fake_file = tmp_path / "Amazon-List-2026-12-17_07-05-00.tsv"
    monkeypatch.setattr(ae, "export_amazon_list", lambda *a, **k: ExportResult(OK, fake_file, 46, 1, 2, 3))
    r = CliRunner().invoke(cli.app, ["export-amazon", "--config", str(cfg), "--data-dir", str(tmp_path)])
    assert r.exit_code == 0, r.output
    assert "Exported 46 item(s)" in r.output

    toasts = []
    monkeypatch.setattr(notify, "toast", lambda *a: toasts.append(a) or True)
    monkeypatch.setattr(ae, "export_amazon_list", lambda *a, **k: ExportResult(SIGNED_OUT, detail="hello, sign in"))
    r2 = CliRunner().invoke(cli.app, ["export-amazon", "--config", str(cfg), "--data-dir", str(tmp_path)])
    assert r2.exit_code == 2
    assert len(toasts) == 1 and "signed out" in toasts[0][0].lower()
