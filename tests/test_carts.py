"""Cart step: plan from the review form, saved plans, cart-add URLs, no duplicate adds, and the
browser step against a fake page (no live sites)."""
from contextlib import contextmanager

import pytest

from arbiter.carts import (
    Pending, amazon_url, mark_added, pending, plan_from_form, results_view, run_cart_step, run_items, save_plan,
    walmart_url, added_rows,
)
from arbiter.config import Settings
from arbiter.db.models import CartPlan
from arbiter.evaluate import evaluate_run
from arbiter.runlog import RunLog
from arbiter.review import read_log
from tests.conftest import D, add_pair, opt
from tests.test_evaluate import make_run, obs

SEL = {
    "amazon": {
        "product_url": "https://www.amazon.com/dp/{asin}", "wait_for": ["#x"], "account": [],
        "challenge": {"captcha_text": ["not a robot"], "captcha_selector": ["#checkpointForm"]},
        "cart_add_confirm": ["input[name='add']"], "cart_subtotal": ["#subtotal"],
        "cart_item": ["[data-asin='{asin}'][data-itemtype='active']"],
        "coupon_clip": ["#vpcButton input[type='checkbox']"],
    },
    "walmart": {
        "product_url": "https://www.walmart.com/ip/{item_id}", "wait_for": ["#x"], "account": [],
        "challenge": {"captcha_text": ["robot or human"]}, "cart_subtotal": ["#subtotal"],
        "cart_add_failed_text": ["unable to add to cart", "having a technical issue"],
    },
}


def P(oid, listing, qty, store="walmart"):
    return Pending(oid, store, listing, qty, "x", "x")


def test_walmart_url_format():
    assert walmart_url([P(1, "672666564", 1), P(2, "10543665", 2)]) == \
        "https://www.walmart.com/sc/cart/addToCart?items=672666564,10543665_2"
    assert walmart_url([]) is None


def test_amazon_url_format():
    assert amazon_url([P(1, "B00EXAMPL1", 1, "amazon"), P(2, "B00EXAMPL2", 3, "amazon")]) == \
        ("https://www.amazon.com/gp/aws/cart/add.html?AssociateTag=YOUR_TAG&ASIN.1=B00EXAMPL1&Quantity.1=1"
         "&ASIN.2=B00EXAMPL2&Quantity.2=3")


@pytest.fixture
def shop(session, settings):
    """Milk (Amazon wins), bread (Walmart wins), berries with a 48 oz other size."""
    milk = add_pair(session, name="Milk", amazon_asin="B00EXAMPL1", walmart_item_id="111", amazon_size=D(128),
                    walmart_size=D(128), size_unit="fl_oz")
    bread = add_pair(session, name="Bread", amazon_asin="B00EXAMPL2", walmart_item_id="222", amazon_size=D(20),
                     walmart_size=D(20))
    berries = add_pair(session, name="Berries", amazon_asin="B00EXAMPL3", walmart_item_id="333", amazon_size=D(16),
                       walmart_size=D(16), others=[("amazon", "B00EXAMPL4", D(48))])
    run = make_run(session)
    obs(session, run, milk, "amazon", "4.00", coupon_type="amount", coupon_value=D("0.50"))
    obs(session, run, milk, "walmart", "4.50")
    obs(session, run, bread, "amazon", "4.00")
    obs(session, run, bread, "walmart", "3.00")
    obs(session, run, berries, "amazon", "5.00")
    obs(session, run, berries, "walmart", "6.00")
    obs(session, run, berries, "amazon", "12.00", option=opt(berries, "amazon", "other"))
    evaluate_run(session, run.id, settings)
    return run, milk, bread, berries


def form_plan(session, run, settings, rows):
    """rows: {product: (option, qty)} as ticked on the review page."""
    items = run_items(session, run, settings)
    return plan_from_form(items, {p.id for p in rows}, {p.id: str(o.id) for p, (o, _) in rows.items()},
                          {p.id: str(q) for p, (_, q) in rows.items()}, added_rows(session, run.id))


def test_run_items_and_plan_from_form(session, settings, shop):
    run, milk, bread, berries = shop
    items = {i.product_id: i for i in run_items(session, run, settings)}
    assert items[milk.id].winner == "amazon" and items[bread.id].winner == "walmart"
    assert len(items[berries.id].picks) == 3
    lines, notes = form_plan(session, run, settings, {
        milk: (opt(milk, "amazon"), 2), berries: (opt(berries, "amazon", "other"), 1)})
    assert notes == []
    by = {l.item.product_id: l for l in lines}
    assert by[milk.id].qty == 2 and by[milk.id].pick.price == D("3.50")  # after the $0.50 coupon
    assert by[berries.id].pick.size == D(48)


def test_option_of_another_item_is_refused(session, settings, shop):
    run, milk, bread, _ = shop
    lines, notes = form_plan(session, run, settings, {milk: (opt(bread, "walmart"), 1)})
    assert lines == [] and "no price in this run" in notes[0]


def test_second_add_sends_only_what_is_not_in_the_cart(session, settings, shop):
    run, milk, bread, _ = shop
    lines, _ = form_plan(session, run, settings, {milk: (opt(milk, "amazon"), 1), bread: (opt(bread, "walmart"), 2)})
    save_plan(session, run.id, lines)
    pend = pending(session, run.id)
    assert walmart_url(pend["walmart"]).endswith("items=222_2")
    mark_added(session, run.id, [(p.option_id, p.qty) for p in pend["walmart"]])
    assert pending(session, run.id)["walmart"] == []
    # Marking the same lines again does not count them twice.
    mark_added(session, run.id, [(opt(bread, "walmart").id, 2)])
    assert session.get(CartPlan, (run.id, opt(bread, "walmart").id)).added_qty == 2

    # Raise bread to 3 and switch milk to Walmart: bread sends only the extra 1.
    lines, _ = form_plan(session, run, settings, {milk: (opt(milk, "walmart"), 1), bread: (opt(bread, "walmart"), 3)})
    save_plan(session, run.id, lines)
    pend = pending(session, run.id)
    assert walmart_url(pend["walmart"]) == "https://www.walmart.com/sc/cart/addToCart?items=222,111"
    assert pend["amazon"] == []  # milk moved: its Amazon line was not added yet, so it is gone


def test_added_item_keeps_its_option_and_cannot_shrink(session, settings, shop):
    run, milk, bread, _ = shop
    lines, _ = form_plan(session, run, settings, {bread: (opt(bread, "walmart"), 2)})
    save_plan(session, run.id, lines)
    mark_added(session, run.id, [(opt(bread, "walmart").id, 2)])
    # Switch to Amazon and lower to 1: refused, with a note.
    lines, notes = form_plan(session, run, settings, {bread: (opt(bread, "amazon"), 1)})
    [l] = lines
    assert l.pick.option_id == opt(bread, "walmart").id and l.qty == 2 and l.locked
    assert "already in the Walmart cart" in notes[0]
    # Unticked: stays, with a note.
    lines, notes = form_plan(session, run, settings, {})
    assert len(lines) == 1 and "unticked" in notes[0]
    save_plan(session, run.id, lines)
    assert pending(session, run.id) == {"amazon": [], "walmart": []}


def test_sns_pick_is_never_planned(session, settings):
    item = add_pair(session, name="Coffee", amazon_asin="B00EXAMPL1", walmart_item_id="111", amazon_size=D(12),
                    walmart_size=D(12))
    run = make_run(session)
    obs(session, run, item, "amazon", "10.00", sns_price=D("8.00"))
    obs(session, run, item, "walmart", "10.00")
    evaluate_run(session, run.id, Settings())
    lines, notes = form_plan(session, run, Settings(), {item: (opt(item, "amazon"), 1)})
    assert lines == [] and "Subscribe & Save" in notes[0]


# ---- browser step with a fake page --------------------------------------------------

class El:
    def __init__(self, page, css):
        self.page, self.css = page, css

    @property
    def first(self):
        return self

    def count(self):
        return 1 if self.css in self.page.els or (self.css == "body") else 0

    def nth(self, i):
        return self

    def text_content(self):
        if self.css == "body":
            return self.page.body
        return self.page.els.get(self.css, "")

    def click(self):
        self.page.clicks.append(self.css)
        self.page.on_click(self.css)

    def get_attribute(self, name):
        return "checkbox" if "checkbox" in self.css else None

    def is_checked(self):
        return False

    def select_option(self, v):
        self.page.selected = v


class FakePage:
    """Each goto sets the page state from `pages`: url -> (body text, {css: text})."""

    def __init__(self, pages, after_click=None):
        self.pages, self.after_click = pages, after_click or {}
        self.url, self.body, self.els = "", "", {}
        self.visited, self.clicks, self.selected = [], [], None
        self.mouse = type("M", (), {"wheel": lambda *a: None})()

    def goto(self, url, **kw):
        self.visited.append(url)
        self.url = url
        key = next((k for k in self.pages if url.startswith(k)), None)
        if key is None:
            raise TimeoutError(f"no page for {url}")
        self.body, self.els = self.pages[key][0], dict(self.pages[key][1])

    def on_click(self, css):
        if css in self.after_click:
            self.body, self.els = self.after_click[css][0], dict(self.after_click[css][1])

    def locator(self, css):
        return El(self, css)

    def wait_for_load_state(self, *a, **kw):
        pass

    def wait_for_timeout(self, ms):
        pass

    def wait_for_selector(self, *a, **kw):
        pass


def fake_browser(page):
    @contextmanager
    def browser():
        yield type("Ctx", (), {"pages": [page]})()
    return browser


@pytest.fixture
def fast(settings):
    settings.browser.page_delay_sec = [0, 0]
    settings.browser.burst_pause_sec = [0, 0]
    return settings


def planned(session, settings, shop):
    run, milk, bread, berries = shop
    lines, _ = form_plan(session, run, settings, {milk: (opt(milk, "amazon"), 1), bread: (opt(bread, "walmart"), 2),
                                                  berries: (opt(berries, "amazon"), 1)})
    save_plan(session, run.id, lines)
    return run


ACTIVE = "[data-asin='{}'][data-itemtype='active']"


def test_dry_run_adds_nothing(session, fast, shop, tmp_path):
    run = planned(session, fast, shop)
    log = RunLog(tmp_path / "run.jsonl")
    results = run_cart_step(session, run, fast, SEL, dry_run=True, log=log,
                            browser=lambda: pytest.fail("a dry run must not open the browser"))
    assert {r.store: r.status for r in results} == {"walmart": "dry_run", "amazon": "dry_run"}
    assert {r.store: r.url is not None for r in results} == {"walmart": True, "amazon": True}
    assert all(r.added_qty == 0 for r in session.query(CartPlan))
    events = [e["event"] for e in read_log(tmp_path / "run.jsonl")]
    assert "cart_dry_url" in events and "cart_url" not in events


def test_full_add_then_second_run_adds_nothing(session, fast, shop, tmp_path):
    run = planned(session, fast, shop)
    page = FakePage({
        "https://www.walmart.com/sc/cart/addToCart": ("Cart", {"#subtotal": "$6.00"}),
        "https://www.amazon.com/dp/": ("Product", {"#vpcButton input[type='checkbox']": "Apply $0.50 coupon"}),
        "https://www.amazon.com/gp/aws/cart/add.html": ("Add these items", {"input[name='add']": ""}),
    }, after_click={"input[name='add']": ("Cart", {"#subtotal": "$8.50", ACTIVE.format("B00EXAMPL1"): "",
                                                   ACTIVE.format("B00EXAMPL3"): ""})})
    log = RunLog(tmp_path / "run.jsonl")
    results = {r.store: r for r in run_cart_step(session, run, fast, SEL, log=log, browser=fake_browser(page))}
    assert results["walmart"].status == "added" and results["walmart"].subtotal == D("6.00")
    assert results["amazon"].status == "added" and results["amazon"].subtotal == D("8.50")
    assert list(results["amazon"].coupons.values()) == ["clipped"]  # milk only has a coupon
    assert page.visited[0] == "https://www.walmart.com/sc/cart/addToCart?items=222_2"
    assert page.visited[1] == "https://www.amazon.com/dp/B00EXAMPL1"  # coupon page before the add
    assert page.visited[2].startswith(
        "https://www.amazon.com/gp/aws/cart/add.html?AssociateTag=YOUR_TAG&ASIN.1=B00EXAMPL3")
    assert all(r.added_ok and r.added_qty == r.qty for r in session.query(CartPlan))

    page.visited.clear()
    again = run_cart_step(session, run, fast, SEL, log=log, browser=fake_browser(page))
    assert page.visited == [] and all(r.status == "nothing" for r in again)

    views = {v.store: v for v in results_view(session, run, fast, SEL, read_log(tmp_path / "run.jsonl"))}
    assert views["walmart"].pending_url is None and views["walmart"].last_status == "added"
    assert views["walmart"].last_url.endswith("items=222_2")
    assert views["amazon"].read_subtotal == "8.50"


def test_walmart_bot_check_marks_nothing(session, fast, shop, tmp_path):
    run = planned(session, fast, shop)
    page = FakePage({
        "https://www.walmart.com/sc/cart/addToCart": ("Robot or human? Press & hold", {}),
        "https://www.amazon.com/dp/": ("Product", {}),
        "https://www.amazon.com/gp/aws/cart/add.html": ("Add", {"input[name='add']": ""}),
    }, after_click={"input[name='add']": ("Cart", {ACTIVE.format("B00EXAMPL1"): "", ACTIVE.format("B00EXAMPL3"): ""})})
    log = RunLog(tmp_path / "run.jsonl")
    results = {r.store: r for r in run_cart_step(session, run, fast, SEL, log=log, browser=fake_browser(page))}
    assert results["walmart"].status == "blocked"
    assert results["amazon"].status == "added"  # one store failing never blocks the other
    w = pending(session, run.id)["walmart"]
    assert [p.qty for p in w] == [2]
    row = session.get(CartPlan, (run.id, w[0].option_id))
    assert row.added_qty == 0 and "bot check" in row.error
    views = {v.store: v for v in results_view(session, run, fast, SEL, read_log(tmp_path / "run.jsonl"))}
    assert views["walmart"].last_status == "blocked"
    assert views["walmart"].pending_url == "https://www.walmart.com/sc/cart/addToCart?items=222_2"


def test_amazon_items_not_seen_in_the_cart_are_not_marked(session, fast, shop, tmp_path):
    """Live test 2026-12-08 (URL without AssociateTag): the add button was clicked, the cart page
    loaded, the items were not there. Only the line shown in the cart counts."""
    run = planned(session, fast, shop)
    page = FakePage({
        "https://www.amazon.com/dp/": ("Product", {}),
        "https://www.amazon.com/gp/aws/cart/add.html": ("Add", {"input[name='add']": ""}),
    }, after_click={"input[name='add']": ("Cart", {ACTIVE.format("B00EXAMPL3"): "",
                                                   "[data-asin='B00EXAMPL1'][data-itemtype='saved']": ""})})
    log = RunLog(tmp_path / "run.jsonl")
    [r] = run_cart_step(session, run, fast, SEL, stores=["amazon"], log=log, browser=fake_browser(page))
    assert r.status == "partial" and "not seen in the cart after clicking add: Milk." in r.message
    [left] = pending(session, run.id)["amazon"]
    assert left.name == "Milk"
    views = {v.store: v for v in results_view(session, run, fast, SEL, read_log(tmp_path / "run.jsonl"))}
    assert views["amazon"].pending_url.endswith("ASIN.1=B00EXAMPL1&Quantity.1=1")


def test_amazon_without_add_button_adds_nothing(session, fast, shop):
    run = planned(session, fast, shop)
    page = FakePage({"https://www.amazon.com/dp/": ("Product", {}),
                     "https://www.amazon.com/gp/aws/cart/add.html": ("Nothing to confirm", {})})
    [r] = run_cart_step(session, run, fast, SEL, stores=["amazon"], log=RunLog(None), browser=fake_browser(page))
    assert r.status == "failed" and "no add button" in r.message
    assert len(pending(session, run.id)["amazon"]) == 2


def test_amazon_bot_check_on_the_cart_add_page_stops(session, fast, shop):
    run = planned(session, fast, shop)
    page = FakePage({
        "https://www.amazon.com/dp/": ("Product", {}),
        "https://www.amazon.com/gp/aws/cart/add.html": ("Check the box to continue. I am human",
                                                        {"#checkpointForm": ""}),
    })
    [r] = run_cart_step(session, run, fast, SEL, stores=["amazon"], log=RunLog(None), browser=fake_browser(page))
    assert r.status == "blocked" and page.clicks == []
    assert len(pending(session, run.id)["amazon"]) == 2


def test_amazon_names_items_the_confirmation_page_calls_unavailable(session, fast, shop):
    """Live 2026-12-08: the page listed "These items are currently unavailable: ... Gala Apples"."""
    run = planned(session, fast, shop)
    page = FakePage({
        "https://www.amazon.com/dp/": ("Product", {}),
        "https://www.amazon.com/gp/aws/cart/add.html": (
            "Add to Shopping Cart Berries Qty: 1 These items are currently unavailable: Amazon Grocery, Milk, 1 Gal",
            {"input[name='add']": ""}),
    }, after_click={"input[name='add']": ("Cart", {ACTIVE.format("B00EXAMPL3"): ""})})
    [r] = run_cart_step(session, run, fast, SEL, stores=["amazon"], log=RunLog(None), browser=fake_browser(page))
    assert r.status == "partial" and r.message == "Amazon said currently unavailable: Milk"


def test_walmart_unable_to_add_marks_nothing(session, fast, shop):
    """Live 2026-12-08: "Unable to add to Cart. Sorry! We're having a technical issue." was taken as added."""
    run = planned(session, fast, shop)
    page = FakePage({"https://www.walmart.com/sc/cart/addToCart": (
        "Unable to add to Cart Sorry! We're having a technical issue. Please try again later. Go to cart", {})})
    [r] = run_cart_step(session, run, fast, SEL, stores=["walmart"], log=RunLog(None), browser=fake_browser(page))
    assert r.status == "failed" and "unable to add to cart" in r.message and r.added == []
    assert [p.qty for p in pending(session, run.id)["walmart"]] == [2]


def test_walmart_still_loading_marks_nothing(session, fast, shop):
    """Live 2026-12-08: the app read Walmart's cart-add page while it was a blank loading page and
    took it as added. Now it waits for the cart or a subtotal; neither showing means not added."""
    run = planned(session, fast, shop)
    page = FakePage({"https://www.walmart.com/sc/cart/addToCart": ("", {})})
    [r] = run_cart_step(session, run, fast, SEL, stores=["walmart"], log=RunLog(None), browser=fake_browser(page))
    assert r.status == "failed" and "did not show the cart" in r.message and r.added == []
    assert [p.qty for p in pending(session, run.id)["walmart"]] == [2]
