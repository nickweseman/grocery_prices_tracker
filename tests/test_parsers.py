"""Parsers against saved HTML, loaded in headless Edge with JavaScript and network off."""
from pathlib import Path

import pytest

from arbiter.stores.amazon import parse_amazon
from arbiter.stores.base import Blocked, ParseError, SignedOut, load_selectors
from arbiter.stores.common import check_page, location_text
from arbiter.stores.walmart import parse_walmart
from tests.conftest import D, FIXTURES

SEL = load_selectors()
SYN = FIXTURES / "synthetic"


@pytest.fixture(scope="module")
def browser():
    pw_mod = pytest.importorskip("playwright.sync_api")
    with pw_mod.sync_playwright() as pw:
        try:
            b = pw.chromium.launch(channel="msedge", headless=True)
        except Exception as e:
            pytest.skip(f"Edge not available: {e}")
        ctx = b.new_context(java_script_enabled=False)
        ctx.route("**/*", lambda route: route.abort())  # never touch the network
        yield ctx
        b.close()


@pytest.fixture
def load(browser):
    pages = []

    def _load(path: Path):
        page = browser.new_page()
        page.set_content(path.read_text(encoding="utf-8"))
        pages.append(page)
        return page

    yield _load
    for p in pages:
        p.close()


# --- Amazon -----------------------------------------------------------------

def test_amazon_sns_and_coupon_on_sns(load):
    page = load(SYN / "amazon_sns_coupon.html")
    check_page(page, SEL["amazon"])
    o = parse_amazon(page, SEL["amazon"])
    assert (o.available, o.list_price, o.sns_price) == (True, D("5.68"), D("5.39"))
    assert (o.coupon_type, o.coupon_value, o.coupon_applies_to_sns) == ("pct", D("0.10"), True)
    assert o.sold_by == "Amazon.com" and o.raw_size_text == "40 Ounce (Pack of 1)"
    assert location_text(page, SEL["amazon"]) == "Houston 77001"


def test_amazon_first_order_coupon_is_sns_only(load):
    """Live 2026-12-08 (WHEAT THINS): "10% off applied at checkout to first order" is a Subscribe &
    Save coupon (its Terms popup says so): it must not lower the cart price."""
    o = parse_amazon(load(SYN / "amazon_sns_first_order_coupon.html"), SEL["amazon"])
    assert (o.list_price, o.sns_price, o.coupon_type, o.coupon_value) == (D("5.98"), D("5.68"), "pct", D("0.1"))
    assert (o.coupon_applies_to_cart, o.coupon_applies_to_sns) == (False, True)


def test_amazon_amount_coupon_no_sns(load):
    o = parse_amazon(load(SYN / "amazon_basic_amount_coupon.html"), SEL["amazon"])
    assert (o.list_price, o.sns_price, o.coupon_type, o.coupon_value) == (D("1024.50"), None, "amount", D("1.50"))
    assert o.coupon_applies_to_sns is None
    assert o.sold_by == "Some Seller" and o.raw_size_text == "12 Count"


def test_amazon_unavailable(load):
    o = parse_amazon(load(SYN / "amazon_unavailable.html"), SEL["amazon"])
    assert o.available is False and o.list_price is None


def test_amazon_no_price_is_parse_error(load):
    with pytest.raises(ParseError):
        parse_amazon(load(SYN / "amazon_no_price.html"), SEL["amazon"])


def test_amazon_signed_out(load):
    with pytest.raises(SignedOut):
        check_page(load(SYN / "amazon_signed_out.html"), SEL["amazon"])


def test_amazon_captcha(load):
    with pytest.raises(Blocked):
        check_page(load(SYN / "amazon_captcha.html"), SEL["amazon"])


# --- Walmart ----------------------------------------------------------------

def test_amazon_checkbox_check_is_a_block(load, tmp_path):
    with pytest.raises(Blocked):
        check_page(load(SYN / "amazon_checkpoint.html"), SEL["amazon"])
    # Found by its form even when its text sits far past where the text scan looks.
    padded = tmp_path / "deep.html"
    padded.write_text((SYN / "amazon_checkpoint.html").read_text(encoding="utf-8")
                      .replace("<p>Amazon Fresh", "<p>" + "filler text " * 5000 + "Amazon Fresh"), encoding="utf-8")
    with pytest.raises(Blocked):
        check_page(load(padded), SEL["amazon"])


def test_walmart_next_data(load):
    page = load(SYN / "walmart_next_data.html")
    check_page(page, SEL["walmart"])
    o = parse_walmart(page, SEL["walmart"])
    # page state wins over the decoy $9.99 in the markup
    assert (o.available, o.list_price, o.walmart_cash) == (True, D("3.48"), D("0.25"))
    assert o.sold_by == "Walmart.com" and o.raw_size_text == "1 Gallon" and o.warnings == []


def test_walmart_ld_json_out_of_stock(load):
    o = parse_walmart(load(SYN / "walmart_ld_json_oos.html"), SEL["walmart"])
    assert (o.available, o.list_price) == (False, D("11.97"))
    assert o.raw_size_text == "Folgers Classic Roast Ground Coffee, 30.5 oz"
    assert "ld+json" in o.warnings[0]


def test_walmart_css_fallback(load):
    o = parse_walmart(load(SYN / "walmart_css_only.html"), SEL["walmart"])
    assert (o.available, o.list_price, o.walmart_cash) == (True, D("4.12"), D("0.40"))
    assert (o.coupon_type, o.coupon_value) == ("amount", D("0.50"))
    assert o.sold_by == "Sold and shipped by Walmart.com"
    assert "CSS selector" in o.warnings[0]


def test_walmart_press_hold_at_end_of_long_page(load, tmp_path):
    """Live 2026-12-08 (list page 2): the dialog sat 185k characters into the page text."""
    f = tmp_path / "late_px.html"
    f.write_text("<html><body><main>" + "<p>Great Value item listing text</p>" * 6000 + "</main>"
                 "<div id='px-captcha-wrapper'><h2>Robot or human?</h2><div id='px-captcha'></div></div></body></html>",
                 encoding="utf-8")
    with pytest.raises(Blocked):
        check_page(load(f), SEL["walmart"])


def test_walmart_signed_out(load):
    with pytest.raises(SignedOut):
        check_page(load(SYN / "walmart_signed_out.html"), SEL["walmart"])


def test_walmart_press_and_hold(load):
    with pytest.raises(Blocked):
        check_page(load(SYN / "walmart_press_hold.html"), SEL["walmart"])


# --- Real saved pages (captured 2026-12-07, scrubbed with tests/tools/make_fixture.py) ----

from arbiter.pricing.units import Size, parse_size_text  # noqa: E402

AMAZON_REAL = [
    # file, price, size in base units
    ("item1.html", "3.96", Size(D(22), "oz")),       # Pepperidge Farm Farmhouse Butter Bread
    ("item2.html", "3.19", Size(D(16), "oz")),       # Amazon Grocery frozen blackberries
    ("item3.html", "5.49", Size(D(32), "fl_oz")),    # Grillo's pickle spears
    ("item4.html", "3.72", Size(D(8), "count")),     # Mission Carb Balance fajita tortillas (typical $9.10)
    ("item5.html", "2.54", Size(D(32), "fl_oz")),    # Amazon Grocery half & half
]


@pytest.mark.parametrize("name,price,size", AMAZON_REAL)
def test_amazon_real_pages(load, name, price, size):
    page = load(FIXTURES / "amazon" / name)
    check_page(page, SEL["amazon"])  # signed in, no challenge
    o = parse_amazon(page, SEL["amazon"])
    assert (o.available, o.list_price, o.sns_price, o.coupon_type) == (True, D(price), None, None)
    assert o.sold_by == "Amazon.com"
    assert parse_size_text(o.raw_size_text) == size
    assert o.warnings == []


def test_walmart_real_page_bread(load):
    page = load(FIXTURES / "walmart" / "item1.html")
    check_page(page, SEL["walmart"])  # signed in, no challenge
    o = parse_walmart(page, SEL["walmart"])
    assert (o.available, o.list_price, o.walmart_cash, o.coupon_type) == (True, D("4.32"), None, None)
    assert o.sold_by == "Walmart.com"
    # "Size" spec on this page is package dimensions; net content is used instead
    assert o.raw_size_text == "22 OZ (1.37 LBS) (624g)"
    assert parse_size_text(o.raw_size_text) == Size(D(22), "oz")
    assert o.warnings == []
    assert location_text(page, SEL["walmart"]) is None or "77001" in location_text(page, SEL["walmart"])


def test_walmart_real_list_page(load):
    from arbiter.stores.walmart_list import parse_walmart_list

    page = load(FIXTURES / "walmart" / "list.html")
    check_page(page, SEL["walmart"])
    r = parse_walmart_list(page, SEL["walmart"])
    assert r.line_item_count == 5 and r.warnings == []
    prices = {k: o.list_price for k, o in r.offers.items()}
    assert prices == {
        "10450338": D("2.54"),   # half & half
        "19757982": D("3.34"),   # tortillas, Rollback (was $3.72)
        "143105821": D("6.88"),  # pickles
        "10543666": D("3.76"),   # blackberries
        "941993352": D("4.32"),  # bread (same as its product page)
    }
    assert all(o.available and o.walmart_cash is None and o.warnings == [] for o in r.offers.values())
    sizes = {k: parse_size_text(o.raw_size_text) for k, o in r.offers.items()}
    assert sizes["10450338"] == Size(D(32), "fl_oz")
    assert sizes["19757982"] == Size(D(8), "count")
    assert sizes["941993352"] == Size(D(22), "oz")


def test_walmart_real_block_page_detected_from_text(load):
    """Real 'Robot or human? / PRESS & HOLD' page saved from a blocked run (2026-12-07).
    Loaded offline the URL is about:blank, so detection must work from page text alone."""
    page = load(FIXTURES / "walmart" / "blocked.html")
    with pytest.raises(Blocked):
        check_page(page, SEL["walmart"])
