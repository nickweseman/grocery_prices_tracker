"""Staged automated Walmart List export: multi-page accumulation, TSV round-trip, retries, day rollover, and CLI."""
import json
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal

import pytest

from arbiter.config import Settings
from arbiter.stores.base import load_selectors
from arbiter.stores.walmart_file import parse_walmart_list_file
from arbiter.walmart_export import (
    ALREADY_DONE,
    BLOCKED,
    ERROR,
    OK,
    SIGNED_OUT,
    STAGED,
    WalmartExportResult,
    export_walmart_step,
    format_tsv,
    page_url,
)

SEL = load_selectors()
LIST_URL = "https://www.walmart.com/lists/WL/00000000-0000-0000-0000-000000000001"


def _page_html(page_num: int, total_items: int, items: list[dict]) -> str:
    payload = {
        "props": {
            "pageProps": {
                "initialData": {
                    "data": {
                        "shoppingListDetails": {
                            "list": {"lineItemCount": total_items},
                            "items": {
                                "listItems": [
                                    {"product": it} for it in items
                                ],
                            },
                        }
                    }
                }
            }
        }
    }
    return (
        "<!doctype html><html><body>"
        f'<a aria-current="page">{page_num}</a>'
        f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(payload)}</script>'
        "</body></html>"
    )


PAGE1_ITEMS = [
    {
        "usItemId": "1001",
        "name": "Whole Milk, 128 fl oz",
        "availabilityStatusV2": {"value": "IN_STOCK"},
        "priceInfo": {"currentPrice": {"price": 3.48}},
    },
    {
        "usItemId": "1002",
        "name": "Frozen Raspberries, 12 oz",
        "availabilityStatusV2": {"value": "IN_STOCK"},
        "priceInfo": {"currentPrice": {"price": 3.96}},
        "rewards": [{"rewardAmount": "0.50"}],
    },
]

PAGE2_ITEMS = [
    {
        "usItemId": "1003",
        "name": "Cheddar Cheese, 8 oz",
        "availabilityStatusV2": {"value": "OUT_OF_STOCK"},
        "priceInfo": {"currentPrice": {"price": 2.24}},
    },
]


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


def fake_browser(browser, html_by_url: dict[str, str]):
    loads: list[str] = []

    @contextmanager
    def open_browser(cfg):
        ctx = browser.new_context(java_script_enabled=False)
        ctx.route("**/*", lambda route: route.abort())
        try:
            yield ctx
        finally:
            ctx.close()

    def load_page(page, url, rng):
        loads.append(url)
        page.set_content(html_by_url[url])

    return open_browser, load_page, loads


def _settings():
    return Settings.model_validate({"walmart": {"list_url": LIST_URL}})


def test_page_url_builder():
    assert page_url(LIST_URL, 1) == LIST_URL
    assert page_url(LIST_URL, 2) == f"{LIST_URL}?page=2"
    assert page_url(f"{LIST_URL}?foo=1", 3) == f"{LIST_URL}?foo=1&page=3"
    assert page_url(f"{LIST_URL}?page=1&foo=1", 4) == f"{LIST_URL}?foo=1&page=4"


def test_staged_multi_page_export_writes_parseable_tsv_and_then_noops(browser, tmp_path):
    html_by_url = {
        LIST_URL: _page_html(1, 3, PAGE1_ITEMS),
        f"{LIST_URL}?page=2": _page_html(2, 3, PAGE2_ITEMS),
    }
    open_browser, load_page, loads = fake_browser(browser, html_by_url)
    out_dir = tmp_path / "downloads"
    data_dir = tmp_path / "data"

    t1 = datetime(2026, 12, 21, 4, 15, 0)
    r1 = export_walmart_step(
        _settings(), SEL, data_dir,
        out_dir=out_dir, open_browser=open_browser, load_page=load_page, now=t1,
    )
    assert r1.status == STAGED
    assert r1.page_read == 1
    assert r1.pages_done == 1 and r1.total_pages == 2
    assert r1.item_count == 2
    assert r1.path is None
    assert not out_dir.exists()

    t2 = datetime(2026, 12, 21, 5, 15, 30)
    r2 = export_walmart_step(
        _settings(), SEL, data_dir,
        out_dir=out_dir, open_browser=open_browser, load_page=load_page, now=t2,
    )
    assert r2.status == OK
    assert r2.page_read == 2
    assert r2.pages_done == 2 and r2.total_pages == 2
    assert r2.item_count == 3
    assert r2.out_of_stock == 1
    assert r2.walmart_cash_count == 1
    assert r2.path == out_dir / "Walmart-List-2026-12-21_05-15-30.tsv"
    assert loads == [LIST_URL, f"{LIST_URL}?page=2"]

    # TSV parses cleanly through walmart_file.py
    parsed = parse_walmart_list_file(r2.path.read_text(encoding="utf-8"), r2.path.name, today=t2.date())
    assert set(parsed.offers) == {"1001", "1002", "1003"}
    assert parsed.offers["1001"].list_price == Decimal("3.48")
    assert parsed.offers["1001"].available is True
    assert parsed.offers["1002"].walmart_cash == Decimal("0.50")
    assert parsed.offers["1003"].available is False

    # Next scheduled slot on the same day exits without opening Edge
    t3 = datetime(2026, 12, 21, 6, 15, 0)
    r3 = export_walmart_step(
        _settings(), SEL, data_dir,
        out_dir=out_dir, open_browser=open_browser, load_page=load_page, now=t3,
    )
    assert r3.status == ALREADY_DONE
    assert r3.path == r2.path
    assert len(loads) == 2  # browser was NOT opened

    # Next day rolls over automatically and starts again from page 1
    t4 = datetime(2026, 12, 22, 4, 15, 0)
    r4 = export_walmart_step(
        _settings(), SEL, data_dir,
        out_dir=out_dir, open_browser=open_browser, load_page=load_page, now=t4,
    )
    assert r4.status == STAGED and r4.page_read == 1
    assert len(loads) == 3


def test_blocked_page_retries_on_next_slot(browser, tmp_path):
    blocked_html = "<html><body><div id='px-captcha'>Press & Hold</div></body></html>"
    html_by_url = {
        LIST_URL: _page_html(1, 3, PAGE1_ITEMS),
        f"{LIST_URL}?page=2": blocked_html,
    }
    open_browser, load_page, loads = fake_browser(browser, html_by_url)
    data_dir = tmp_path / "data"
    out_dir = tmp_path / "downloads"
    day = datetime(2026, 12, 21, 4, 15, 0)

    r1 = export_walmart_step(_settings(), SEL, data_dir, out_dir=out_dir, open_browser=open_browser, load_page=load_page, now=day)
    assert r1.status == STAGED and r1.page_read == 1

    r2 = export_walmart_step(_settings(), SEL, data_dir, out_dir=out_dir, open_browser=open_browser, load_page=load_page, now=day.replace(hour=5))
    assert r2.status == BLOCKED and r2.page_read == 2
    assert len(list((data_dir / "debug" / "walmart-export").rglob("*-p2-blocked.html"))) == 1

    # On the next slot, page 2 succeeds and completes the export
    html_by_url[f"{LIST_URL}?page=2"] = _page_html(2, 3, PAGE2_ITEMS)
    r3 = export_walmart_step(_settings(), SEL, data_dir, out_dir=out_dir, open_browser=open_browser, load_page=load_page, now=day.replace(hour=6))
    assert r3.status == OK and r3.page_read == 2 and r3.item_count == 3


def test_wrong_page_rendered_returns_error(browser, tmp_path):
    html_by_url = {
        LIST_URL: _page_html(1, 3, PAGE1_ITEMS),
        f"{LIST_URL}?page=2": _page_html(1, 3, PAGE1_ITEMS),  # redirected back to page 1
    }
    open_browser, load_page, _ = fake_browser(browser, html_by_url)
    data_dir = tmp_path / "data"
    day = datetime(2026, 12, 21, 4, 15, 0)
    assert export_walmart_step(_settings(), SEL, data_dir, out_dir=tmp_path / "dl", open_browser=open_browser, load_page=load_page, now=day).status == STAGED
    r2 = export_walmart_step(_settings(), SEL, data_dir, out_dir=tmp_path / "dl", open_browser=open_browser, load_page=load_page, now=day.replace(hour=5))
    assert r2.status == ERROR and "rendered page 1" in (r2.detail or "")
    assert len(list((data_dir / "debug" / "walmart-export").rglob("*-p2-wrong_page.html"))) == 1


def test_format_tsv_layout():
    tsv = format_tsv([{"id": "1001", "name": "Milk\tGallon\nFresh", "price": "$3.48", "stock": "In Stock", "cash": ""}])
    lines = tsv.split("\r\n")
    assert lines[0] == "Walmart ID\tProduct Name\tPrice\tStock Status\tWalmart Cash"
    assert lines[1] == "1001\tMilk Gallon Fresh\t$3.48\tIn Stock\t—"


def test_cli_export_walmart_statuses_and_signed_out_toast(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    import arbiter.cli as cli
    import arbiter.notify as notify
    import arbiter.walmart_export as we

    cfg = tmp_path / "config.yaml"
    cfg.write_text(f'walmart:\n  list_url: "{LIST_URL}"\n')
    monkeypatch.setattr("arbiter.runlock.DEFAULT_LOCK", tmp_path / "run.lock")

    monkeypatch.setattr(we, "export_walmart_step", lambda *a, **k: WalmartExportResult(STAGED, page_read=1, pages_done=1, total_pages=4, item_count=20))
    r1 = CliRunner().invoke(cli.app, ["export-walmart", "--config", str(cfg), "--data-dir", str(tmp_path)])
    assert r1.exit_code == 0 and "Staged Walmart page 1/4" in r1.output

    fake_file = tmp_path / "Walmart-List-2026-12-21_07-15-00.tsv"
    monkeypatch.setattr(we, "export_walmart_step", lambda *a, **k: WalmartExportResult(OK, path=fake_file, page_read=4, pages_done=4, total_pages=4, item_count=64))
    r2 = CliRunner().invoke(cli.app, ["export-walmart", "--config", str(cfg), "--data-dir", str(tmp_path)])
    assert r2.exit_code == 0 and "Exported 64 item(s) across 4 page(s)" in r2.output

    monkeypatch.setattr(we, "export_walmart_step", lambda *a, **k: WalmartExportResult(ALREADY_DONE, path=fake_file, item_count=64))
    r3 = CliRunner().invoke(cli.app, ["export-walmart", "--config", str(cfg), "--data-dir", str(tmp_path)])
    assert r3.exit_code == 0 and "already complete" in r3.output

    toasts = []
    monkeypatch.setattr(notify, "toast", lambda *a: toasts.append(a) or True)
    monkeypatch.setattr(we, "export_walmart_step", lambda *a, **k: WalmartExportResult(SIGNED_OUT, page_read=2, detail="sign in"))
    r4 = CliRunner().invoke(cli.app, ["export-walmart", "--config", str(cfg), "--data-dir", str(tmp_path)])
    assert r4.exit_code == 2
    assert len(toasts) == 1 and "signed out" in toasts[0][0].lower()
