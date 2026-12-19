"""Web app pages and actions, with a fake launcher (no browser, no subprocesses)."""
import pytest
from sqlalchemy import select
from fastapi.testclient import TestClient

from arbiter.db import open_session
from arbiter.db.models import Observation, Option, Product
from arbiter.evaluate import evaluate_runs
from arbiter.fetchitem import FetchResult, StoreFetch
from arbiter.web.jobs import FetchStatus
from tests.conftest import D, FIXTURES, add_pair, opt
from tests.test_evaluate import SEL, make_run, obs

BASE = "http://127.0.0.1:8765"


def flat(html: str) -> str:
    """The page with runs of whitespace collapsed, for checks that span template line breaks."""
    return " ".join(html.split())


class FakeLauncher:
    def __init__(self):
        self.runs, self.fetches, self.logins = [], [], 0
        self.fetch_result: FetchStatus = FetchStatus("running")
        self.active = False

    def run_active(self):
        return self.active

    def start_run(self, store=None, walmart_file=None):
        self.runs.append(store)
        self.walmart_file = walmart_file
        self.active = True

    def run_failure(self):
        return None

    def start_fetch(self, asin, wid):
        self.fetches.append((asin, wid))
        return "job1"

    def fetch_status(self, job):
        return self.fetch_result

    def start_login(self):
        self.logins += 1

    carts: list = []
    carts_running = False

    def start_carts(self, run_id):
        self.carts = [*self.carts, run_id]
        self.carts_running = True

    def carts_active(self):
        return self.carts_running

    def carts_failure(self):
        return None

    def busy(self):
        return self.active or self.carts_running


@pytest.fixture
def launcher():
    return FakeLauncher()


@pytest.fixture
def client(db_path, tmp_path, launcher):
    from arbiter.web.app import create_app
    cfg = tmp_path / "config.yaml"
    cfg.write_text("{}\n")
    app = create_app(db_path, cfg, tmp_path / "data", launcher=launcher, selectors=SEL)
    return TestClient(app, base_url=BASE)


@pytest.fixture
def s(db_path):
    sess = open_session(db_path)
    yield sess
    sess.close()


def milk(s):
    return add_pair(s, name="Milk", amazon_asin="B00EXAMPL1", walmart_item_id="111",
                    amazon_size=D(128), walmart_size=D(128), size_unit="fl_oz")


def test_review_empty_then_with_run(client, s, settings):
    r = client.get("/")
    assert r.status_code == 200 and "No finished runs yet" in r.text
    item = milk(s)
    run = make_run(s)
    obs(s, run, item, "amazon", "4.00")
    obs(s, run, item, "walmart", "4.50")
    evaluate_runs(s, settings)
    r = client.get("/")
    assert r.status_code == 200
    assert "Strong Buy" in r.text and "13.3%" in r.text and "2.97¢/fl oz" in r.text
    assert 'name="approve" value="1" checked' in r.text
    assert f'value="{opt(item, "amazon").id}" data-store="amazon" data-price="4.00" data-qty="1" selected' in flat(r.text)
    assert client.get(f"/?run={run.id}").status_code == 200
    assert client.get("/?run=999").status_code == 404


def test_runs_pages(client, s, settings):
    item = milk(s)
    run = make_run(s, status="partial")
    obs(s, run, item, "amazon", "4.00")
    evaluate_runs(s, settings)
    r = client.get("/runs")
    assert r.status_code == 200 and "partial" in r.text and "Amazon" in r.text
    assert client.get(f"/runs/{run.id}").status_code == 200
    assert client.get("/runs/42").status_code == 404


def test_run_now(client, launcher):
    r = client.post("/runs/start", data={"store": "walmart"})
    assert r.status_code == 200 and "Starting a price check" in r.text
    assert launcher.runs == ["walmart"]
    r = client.post("/runs/start", data={"store": ""})
    assert "already in progress" in r.text and launcher.runs == ["walmart"]
    assert client.post("/runs/start", data={"store": "target"}).status_code == 400
    assert "Starting a price check" in client.get("/runs/current").text


def test_cross_site_posts_are_refused(client, launcher):
    r = client.post("/runs/start", data={"store": ""}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    r = client.post("/runs/start", data={"store": ""}, headers={"Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403
    assert launcher.runs == []
    r = client.post("/runs/start", data={"store": ""}, headers={"Origin": BASE})
    assert r.status_code == 200 and launcher.runs == [None]


def test_other_host_names_are_refused(db_path, tmp_path, launcher):
    from arbiter.web.app import create_app
    app = create_app(db_path, tmp_path / "none.yaml", tmp_path, launcher=launcher, selectors=SEL)
    assert TestClient(app, base_url="http://attacker.example").get("/").status_code == 400


def test_login_button(client, launcher):
    r = client.post("/login")
    assert r.status_code == 200 and launcher.logins == 1


def test_add_item_flow(client, launcher, s):
    r = client.post("/items/fetch", data={"amazon": "https://www.amazon.com/dp/B00EXAMPL1?th=1",
                                          "walmart": "https://www.walmart.com/ip/Milk/111"})
    assert r.status_code == 200 and 'hx-get="/items/fetch/job1"' in r.text
    assert launcher.fetches == [("B00EXAMPL1", "111")]
    assert 'every 2s' in client.get("/items/fetch/job1").text

    launcher.fetch_result = FetchStatus("done", result=FetchResult(
        "B00EXAMPL1", "111",
        StoreFetch(ok=True, title="Amazon Milk 1 Gallon", available=True, list_price="4.00",
                   raw_size_text="128 Fl Oz", size="128", unit="fl_oz"),
    ).to_dict())
    r = client.get("/items/fetch/job1")
    assert r.status_code == 200
    page = flat(r.text)
    assert 'value="Amazon Milk 1 Gallon"' in page and 'name="amazon_size" inputmode="decimal" value="128"' in page
    assert 'name="walmart_size" inputmode="decimal" value=""' in page and "Walmart was not read" in page
    assert 'name="walmart_listing" value="111"' in r.text
    assert '<option value="fl_oz" selected>' in r.text

    form = {"name": "Milk", "amazon_listing": "B00EXAMPL1", "walmart_listing": "111", "amazon_size": "128",
            "walmart_size": "128", "size_unit": "fl_oz", "amazon_qty": "2", "walmart_qty": "1", "category": "", "notes": ""}
    r = client.post("/items", data=form, follow_redirects=False)
    assert r.status_code == 400 and "confirm the sizes" in r.text
    r = client.post("/items", data={**form, "sizes_ok": "1"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/items/1"
    item = s.get(Product, 1)
    assert item.preferred("amazon").qty == 2 and item.preferred("amazon").size == D(128)
    assert item.preferred("walmart").listing_id == "111"
    r = client.post("/items", data={**form, "sizes_ok": "1"})
    assert r.status_code == 400 and "already used by item 1" in r.text
    r = client.post("/items/fetch", data={"amazon": "B00EXAMPL1", "walmart": "111"})
    assert "already used by item 1" in r.text and len(launcher.fetches) == 1


def test_add_item_fetch_errors(client, launcher):
    launcher.fetch_result = FetchStatus("done", result=FetchResult(
        "B00EXAMPL1", "111", StoreFetch(error="blocked by a bot check (not solved automatically)")).to_dict())
    r = client.get("/items/fetch/job1")
    assert "blocked by a bot check" in r.text and 'name="sizes_ok"' in r.text
    launcher.fetch_result = FetchStatus("failed", error="Another run is already using the browser profile")
    assert "Another run" in client.get("/items/fetch/job1").text
    r = client.post("/items/fetch", data={"amazon": "not an asin", "walmart": "111"})
    assert "no Amazon ASIN" in r.text and launcher.fetches == []
    r = client.post("/items/fetch", data={"amazon": "B00EXAMPL1", "walmart": "111", "manual": "1"})
    assert 'name="sizes_ok"' in r.text and launcher.fetches == []


def test_add_item_sold_at_one_store(client, launcher, s):
    r = client.post("/items/fetch", data={"amazon": "", "walmart": "https://www.walmart.com/ip/Sweet-Potato/44390964"})
    assert 'name="sizes_ok"' in r.text and launcher.fetches == []  # nothing to fetch without Amazon
    form = {"name": "Sweet Potato", "walmart_listing": "44390964", "walmart_size": "17.27", "size_unit": "oz",
            "sizes_ok": "1"}
    r = client.post("/items", data=form, follow_redirects=False)
    assert r.status_code == 303
    item = s.get(Product, 1)
    assert item.preferred("amazon") is None and item.preferred("walmart").size == D("17.27")
    assert "not sold there" in client.get("/items").text
    r = client.post("/items/fetch", data={"amazon": "", "walmart": ""})
    assert "Paste an Amazon link" in r.text


def test_fetch_refused_while_running(client, launcher):
    launcher.active = True
    r = client.post("/items/fetch", data={"amazon": "B00EXAMPL1", "walmart": "111"})
    assert "A run is using the browser" in r.text and launcher.fetches == []


def test_items_list_edit_deactivate_delete(client, s):
    milk(s)
    assert "Milk" in client.get("/items").text
    assert "Milk" in client.get("/items/1").text
    assert "25%" in client.get("/items/1/edit").text  # the default threshold is shown
    r = client.post("/items/1/edit", data={"name": "Whole Milk", "size_unit": "fl_oz", "suggest_larger_threshold": "30%",
                                           "suggest_smaller_threshold": ""}, follow_redirects=False)
    assert r.status_code == 303
    s.expire_all()
    p = s.get(Product, 1)
    assert p.name == "Whole Milk" and p.suggest_larger_threshold == D("0.3") and p.suggest_smaller_threshold is None
    assert 'value="30%"' in client.get("/items/1/edit").text
    r = client.post("/items/1/edit", data={"name": "X", "size_unit": "grams"})
    assert r.status_code == 400 and "Not saved" in r.text

    client.post("/items/1/active", data={"active": "0"})
    assert "Whole Milk" not in client.get("/items").text
    assert "Whole Milk" in client.get("/items?show=inactive").text
    assert "Whole Milk" not in client.get("/items?show=all&q=bread").text

    assert client.post("/items/1/delete", data={}).status_code == 400
    r = client.post("/items/1/delete", data={"confirm": "delete"}, follow_redirects=False)
    assert r.status_code == 303
    assert client.get("/items/1").status_code == 404


def test_csv_import_export(client):
    data = (FIXTURES / "items_5.csv").read_bytes()
    r = client.post("/items/import", files={"file": ("items.csv", data, "text/csv")})
    assert r.status_code == 200 and "Imported 5 new" in r.text
    r = client.get("/items/export.csv")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert len(r.text.splitlines()) == 12  # one row per listing
    r = client.post("/items/import", files={"file": ("bad.csv", b"name,bogus\nx,y\n", "text/csv")})
    assert r.status_code == 400 and "unknown columns" in r.text


AMAZON_FILE = "ASIN\tProduct Name\tPrice\nB00EXAMPL1\tRaspberries\t$4.00\n".encode()


def test_compare_two_files_makes_one_run_from_exactly_those(client, launcher, s, tmp_path):
    from arbiter.db.models import Observation, Run, SlotCheck

    add_pair(s, name="Raspberries", amazon_asin="B00EXAMPL1", walmart_item_id="10543665",
             amazon_size=D(12), walmart_size=D(12), size_unit="oz")
    page_ = client.get("/").text
    assert "Compare two files" in page_ and "Read in Edge" in page_ and "latest Amazon file and latest Walmart file" in page_
    assert "Upload Walmart List and Run" not in page_ and "Add export file" not in page_
    walmart = (FIXTURES / "Walmart-List-2026-12-07.tsv").read_bytes()
    r = client.post("/exports/compare", files={"amazon": ("Amazon-List-2026-12-01_06-00-00.tsv", AMAZON_FILE, "text/plain"),
                                               "walmart": ("Walmart-List-2026-12-07.tsv", walmart, "text/plain")})
    [run] = s.scalars(select(Run)).all()
    assert r.status_code == 200 and r.headers.get("HX-Redirect") == f"/?run={run.id}"
    assert run.trigger == "export" and launcher.runs == []  # no browser
    s.expire_all()
    stores = {o.store for o in s.scalars(select(Observation).where(Observation.run_id == run.id))}
    assert stores == {"amazon", "walmart"}
    assert s.scalars(select(SlotCheck)).all() == []  # a chosen, maybe old, file says nothing about slots now
    review = client.get(f"/?run={run.id}").text
    assert "Waiting for your" not in review and "Amazon-List-2026-12-01_06-00-00.tsv" in review


def test_compare_two_files_errors(client, launcher, s):
    from arbiter.db.models import Run

    walmart = (FIXTURES / "Walmart-List-2026-12-07.tsv").read_bytes()
    r = client.post("/exports/compare", files={"amazon": ("Walmart-List-x.tsv", walmart, "text/plain"),
                                               "walmart": ("Walmart-List-y.tsv", walmart, "text/plain")})
    assert r.status_code == 400 and "is not an Amazon list export (it is a Walmart one)" in r.text
    r = client.post("/exports/compare", files={"amazon": ("a.tsv", bytes([0xFF, 0xFE]), "text/plain"),
                                               "walmart": ("w.tsv", walmart, "text/plain")})
    assert r.status_code == 400 and "UTF-8" in r.text
    assert s.scalars(select(Run)).all() == [] and launcher.runs == []


def test_ignore_needs_attention_notes(client, s, settings):
    import json as _json
    item = milk(s)
    run = make_run(s)
    obs(s, run, item, "amazon", "4.00", raw_size_text="Bite",
        parse_warnings=_json.dumps(["size not understood: 'Bite'", "page unit oz differs from catalog unit fl_oz"]))
    obs(s, run, item, "walmart", None, available=False, parse_warnings=_json.dumps(["out of stock on the Walmart list"]))
    evaluate_runs(s, settings)
    r = client.get("/")
    assert "size not understood: &#39;Bite&#39;" in r.text and "page unit oz differs" in r.text
    assert "out of stock on the Walmart list" not in r.text  # unavailable, not a problem

    a = opt(item, "amazon")
    note = _json.dumps([a.id, "size not understood: 'Bite'"])
    r = client.post("/attention/ignore", data={"note": [note], "back": f"/?run={run.id}"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/?run={run.id}"
    client.post("/attention/ignore", data={"note": [note]})  # ignoring twice is harmless
    r = client.get("/")
    assert "Bite&#39;</td>" not in r.text and "page unit oz differs" in r.text and "1 ignored note hidden" in r.text

    r = client.get(f"/items/{item.id}")
    assert "Ignored notes" in r.text and "Show again" in r.text
    client.post(f"/items/{item.id}/unignore", data={"option_id": a.id, "message": "size not understood: 'Bite'"})
    assert "Ignored notes" not in client.get(f"/items/{item.id}").text
    assert "size not understood: &#39;Bite&#39;" in client.get("/").text


def test_ignore_rejects_bad_input(client, s):
    import json as _json
    milk(s)
    assert client.post("/attention/ignore", data={"note": ["nope"]}).status_code == 400
    assert client.post("/attention/ignore", data={"note": [_json.dumps([1, "amazon", "x"])]}).status_code == 400
    assert client.post("/attention/ignore", data={"note": [_json.dumps([1, ""])]}).status_code == 400
    assert client.post("/attention/ignore", data={"note": [_json.dumps([99, "x"])]}).status_code == 404
    r = client.post("/attention/ignore", data={"note": [_json.dumps([1, "x"])], "back": "//evil.example"},
                    follow_redirects=False)
    assert r.headers["location"] == "/"


def test_item_page_listing_forms(client, s):
    item = milk(s)
    r = client.post(f"/items/{item.id}/options", data={"store": "walmart", "listing": "https://www.walmart.com/ip/x/222",
                                                      "size": "64", "qty": "1", "role": "other"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/items/{item.id}#options"
    s.expire_all()
    half = next(o for o in s.get(Product, item.id).options if o.listing_id == "222")
    assert half.role == "other" and half.size == D(64)
    page = client.get(f"/items/{item.id}").text
    assert "Store listings" in page and "222" in page

    # a listing used elsewhere is refused with the reason
    other = add_pair(s, name="Bread", amazon_asin="B00EXAMPL2", walmart_item_id="333")
    r = client.post(f"/items/{other.id}/options", data={"store": "walmart", "listing": "222", "size": "1"})
    assert r.status_code == 200 and "already used by item 1" in r.text

    # make the half gallon preferred: the gallon becomes an other size
    client.post(f"/options/{half.id}/edit", data={"size": "64", "qty": "2", "role": "preferred", "active": "1"})
    s.expire_all()
    p = s.get(Product, item.id)
    assert p.preferred("walmart").id == half.id and p.preferred("walmart").qty == 2
    assert s.get(Option, opt(item, "walmart", role="other").id).listing_id == "111"
    r = client.post(f"/options/{half.id}/edit", data={"size": "-3", "qty": "1", "role": "other", "active": "1"})
    assert "Not saved" in r.text

    half_id = half.id
    assert client.post(f"/options/{half_id}/delete", data={}).status_code == 400
    client.post(f"/options/{half_id}/delete", data={"confirm": "delete"})
    s.expire_all()
    assert s.get(Option, half_id) is None
    assert client.post("/options/999/edit", data={"size": "1"}).status_code == 404


def test_review_shows_size_suggestion(client, s, settings):
    item = add_pair(s, name="Frozen Berries", amazon_asin="B0BERRY016", walmart_item_id="16", amazon_size=D(16),
                    walmart_size=D(16), size_unit="oz", others=[("amazon", "B0BERRY048", D(48))])
    run = make_run(s)
    obs(s, run, item, "amazon", "4.00")
    obs(s, run, item, "walmart", "4.50")
    obs(s, run, item, "amazon", "8.00", option=opt(item, "amazon", role="other"))
    evaluate_runs(s, settings)
    r = client.get("/")
    assert "Larger size: Amazon 48 oz, 33% cheaper per oz, +$4.00" in flat(r.text)
    assert "Amazon 48 oz (other size)" in r.text


# ---- cart step (Phase 4) ------------------------------------------------------------

def cart_setup(s, settings):
    """Milk wins at Amazon ($4.00), bread at Walmart ($3.00): both carts short of their minimums."""
    m = milk(s)
    bread = add_pair(s, name="Bread", amazon_asin="B00EXAMPL2", walmart_item_id="222", amazon_size=D(20),
                     walmart_size=D(20))
    run = make_run(s)
    obs(s, run, m, "amazon", "4.00")
    obs(s, run, m, "walmart", "4.50")
    obs(s, run, bread, "amazon", "4.00")
    obs(s, run, bread, "walmart", "3.00")
    evaluate_runs(s, settings)
    return run, m, bread


def review_form(m, bread, qty_bread="2"):
    return {"approve": [str(m.id), str(bread.id)],
            f"option-{m.id}": str(opt(m, "amazon").id), f"qty-{m.id}": "1",
            f"option-{bread.id}": str(opt(bread, "walmart").id), f"qty-{bread.id}": qty_bread}


def test_cart_plan_confirm_add_and_mark(client, launcher, s, settings):
    from arbiter.db.models import CartPlan
    run, m, bread = cart_setup(s, settings)
    r = client.post(f"/runs/{run.id}/plan", data=review_form(m, bread))
    page = flat(r.text)
    assert r.status_code == 200 and "Confirm the cart plan" in page
    assert "Amazon is $21.00 short." in page and "Walmart is $29.00 short." in page
    assert 'name="extra"' in page  # both short: extras suggested, not ticked
    assert "addToCart?items=222_2" in page and "AssociateTag=YOUR_TAG&amp;ASIN.1=B00EXAMPL1&amp;Quantity.1=1" in page
    lines = [f"{m.id}:{opt(m, 'amazon').id}:1", f"{bread.id}:{opt(bread, 'walmart').id}:2"]

    # Ticking "raise bread to 3" updates the totals.
    extra = f"qty:{bread.id}:{opt(bread, 'walmart').id}:3"
    r = client.post(f"/runs/{run.id}/plan/preview", data={"line": lines, "extra": [extra]})
    assert "$9.00" in r.text and "addToCart?items=222_3" in r.text

    r = client.post(f"/runs/{run.id}/carts", data={"line": lines, "extra": [extra]})
    assert r.status_code == 200 and r.headers["HX-Redirect"] == f"/runs/{run.id}/carts"
    assert launcher.carts == []  # the app never opens the stores for carts (decided 2026-12-08)
    rows = {row.option_id: row for row in s.query(CartPlan)}
    assert rows[opt(bread, "walmart").id].qty == 3 and rows[opt(m, "amazon").id].qty == 1

    # The review page now shows the saved plan; the results page the URLs to open.
    assert "Cart results for this run" in client.get("/").text
    launcher.carts_running = False
    page = flat(client.get(f"/runs/{run.id}/carts").text)
    assert "Walmart cart is $26.00 short of $35.00." in page
    url = "https://www.walmart.com/sc/cart/addToCart?items=222_3"
    assert f'href="{url}"' in page and "mark these Walmart items added" in page
    key = f"{opt(bread, 'walmart').id}_3"

    # A stale page cannot mark anything; the matching URL marks the Walmart lines.
    r = client.post(f"/runs/{run.id}/carts/mark-added", data={"store": "walmart", "expect": key + ",1"},
                    follow_redirects=True)
    assert "nothing was marked" in r.text
    r = client.post(f"/runs/{run.id}/carts/mark-added", data={"store": "walmart", "expect": key},
                    follow_redirects=True)
    assert "Marked 1 Walmart line(s) as added." in r.text
    s.expire_all()
    assert s.get(CartPlan, (run.id, opt(bread, "walmart").id)).added_qty == 3
    assert "in the cart" in r.text


def test_cart_add_refused_when_empty_allowed_while_busy(client, launcher, s, settings):
    run, m, bread = cart_setup(s, settings)
    r = client.post(f"/runs/{run.id}/carts", data={})
    assert "Nothing to add" in r.text and launcher.carts == []
    launcher.active = True  # a price check running does not matter: saving the plan uses no browser
    r = client.post(f"/runs/{run.id}/carts", data={"line": [f"{m.id}:{opt(m, 'amazon').id}:1"]})
    assert r.headers["HX-Redirect"] == f"/runs/{run.id}/carts" and launcher.carts == []
    assert client.post(f"/runs/{run.id}/carts", data={"line": ["x"]}).status_code == 400
    assert client.post("/runs/999/plan", data={}).status_code == 404


def test_cart_status_polling(client, launcher, s, settings):
    run, m, bread = cart_setup(s, settings)
    launcher.carts_running = True
    assert "Adding items" in client.get(f"/runs/{run.id}/carts/status").text
    launcher.carts_running = False
    assert client.get(f"/runs/{run.id}/carts/status").headers.get("HX-Refresh") == "true"
    assert "No cart plan for this run yet" in client.get(f"/runs/{run.id}/carts").text


def test_cart_results_lists_coupons_to_clip(client, s, settings):
    """With no automated add, the user clips Amazon coupons themselves before opening the URL."""
    run, m, bread = cart_setup(s, settings)
    ob = s.query(Observation).filter_by(run_id=run.id, option_id=opt(m, "amazon").id).one()
    ob.coupon_type, ob.coupon_value = "pct", D("0.10")
    s.commit()
    client.post(f"/runs/{run.id}/carts", data={"line": [f"{m.id}:{opt(m, 'amazon').id}:1"]})
    page = flat(client.get(f"/runs/{run.id}/carts").text)
    assert "First clip these coupons" in page and "Add to Cart" in page
    assert f'href="https://www.amazon.com/dp/{opt(m, "amazon").listing_id}"' in page


# ---- Phase 5: waiting for the Walmart export --------------------------------------------

def test_review_waits_for_walmart_export_then_reloads(client, s, tmp_path):
    from arbiter.config import Settings
    from arbiter.db.models import Run, utcnow
    from arbiter.runlog import RunLog

    m = milk(s)
    run = Run(trigger="schedule", status="completed", started_at=utcnow(), finished_at=utcnow())
    s.add(run)
    s.commit()
    obs(s, run, m, "amazon", "4.00")
    evaluate_runs(s, Settings())
    page = flat(client.get("/").text)
    assert "Waiting for your Walmart export." in page and f'hx-get="/runs/{run.id}/walmart-wait"' in page
    assert "arbiter attach-export" in page  # no watcher in tests
    r = client.get(f"/runs/{run.id}/walmart-wait")
    assert r.status_code == 200 and "Waiting for your Walmart export" in r.text and "HX-Refresh" not in r.headers
    obs(s, run, m, "walmart", "3.00")
    log = RunLog(tmp_path / "data" / "logs" / f"run-{run.id}.jsonl")
    log.event("walmart_attached", file="Walmart-List-a.tsv")
    log.event("walmart_export_ignored", file="Walmart-List-b.tsv")
    r = client.get(f"/runs/{run.id}/walmart-wait")
    assert r.headers.get("HX-Refresh") == "true"
    page = flat(client.get("/").text)
    assert "Waiting for your Walmart export" not in page
    assert "Walmart prices from your export Walmart-List-a.tsv, added" in page
    assert "A later Walmart export (Walmart-List-b.tsv) was not used" in page
    assert client.get("/runs/999/walmart-wait").status_code == 404


def test_old_amazon_only_run_shows_no_banner(client, s):
    m = milk(s)
    run = make_run(s)  # a fixed day in the past
    obs(s, run, m, "amazon", "4.00")
    assert "Waiting for your Walmart export" not in client.get("/").text


def test_add_walmart_to_a_chosen_run(client, s, tmp_path):
    """A re-run that read Amazon only can take Walmart prices from an earlier run, or from a file."""
    from arbiter.db.models import Run

    m = milk(s)
    first = make_run(s)
    obs(s, first, m, "amazon", "4.00")
    obs(s, first, m, "walmart", "3.00")
    second = make_run(s, day=1)
    obs(s, second, m, "amazon", "4.10")
    page = flat(client.get(f"/?run={second.id}").text)
    assert "This run has no Walmart prices." in page and f'<option value="{first.id}">Run {first.id}' in page
    r = client.post(f"/runs/{second.id}/walmart/copy", data={"from_run": second.id})
    assert r.status_code == 400 and "Not copied" in r.text
    r = client.post(f"/runs/{second.id}/walmart/copy", data={"from_run": first.id})
    assert r.status_code == 200 and r.headers.get("HX-Refresh") == "true"
    page = flat(client.get(f"/?run={second.id}").text)
    assert "This run has no Walmart prices." not in page and f"Walmart prices copied from run {first.id}" in page
    assert s.query(Observation).filter_by(run_id=second.id, store="walmart").count() == 1

    third = make_run(s, day=2)
    obs(s, third, m, "amazon", "4.20")
    tsv = "Walmart ID\tProduct Name\tPrice\tStock Status\tWalmart Cash\n111\tGreat Value Milk, 128 fl oz\t$2.90\tIn Stock\t—\n"
    r = client.post(f"/runs/{third.id}/walmart/upload", files={"file": ("Walmart-List-x.tsv", tsv.encode())})
    assert r.status_code == 200 and r.headers.get("HX-Refresh") == "true"
    assert s.query(Observation).filter_by(run_id=third.id, store="walmart").one().list_price == D("2.90")
    r = client.post(f"/runs/{third.id}/walmart/upload", files={"file": ("Walmart-List-y.tsv", tsv.encode())})
    assert r.status_code == 400 and "already has Walmart prices" in r.text
    assert client.post("/runs/999/walmart/copy", data={"from_run": first.id}).status_code == 404


def test_duration_mentions_the_retry_wait(client, s, tmp_path):
    from arbiter.runlog import RunLog

    m = milk(s)
    run = make_run(s)
    obs(s, run, m, "amazon", "4.00")
    obs(s, run, m, "walmart", "3.00")
    RunLog(tmp_path / "data" / "logs" / f"run-{run.id}.jsonl").event("retry_scheduled", store="amazon", minutes=20)
    assert "includes a 20-minute wait before the Amazon retry" in flat(client.get(f"/runs/{run.id}").text)
    assert "includes a 20-minute wait before the Amazon retry" in flat(client.get(f"/?run={run.id}").text)


# ---- Custom hostname (Cloudflare Tunnel + Access, 2026-12-19) ---------------------------

REMOTE = "https://tunnel.example.test"


@pytest.fixture
def remote(db_path, tmp_path, launcher):
    """The app opened through a tunnel hostname listed in data/allowed_hosts.txt."""
    from arbiter.web.app import create_app
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    (data / "allowed_hosts.txt").write_text("# tunnel\nTunnel.Example.Test\n\n", encoding="utf-8")
    cfg = tmp_path / "config.yaml"
    cfg.write_text("{}\n")
    app = create_app(db_path, cfg, data, launcher=launcher, selectors=SEL)
    return TestClient(app, base_url=REMOTE)


def test_load_allowed_hosts(tmp_path):
    from arbiter.web.app import load_allowed_hosts
    assert load_allowed_hosts(tmp_path) == []
    (tmp_path / "allowed_hosts.txt").write_text("\ufeffa.example.test  # x\n\nA.example.test\nb.example.test\n",
                                                encoding="utf-8")
    assert load_allowed_hosts(tmp_path) == ["a.example.test", "b.example.test"]


def test_listed_host_is_served_and_others_still_refused(remote, db_path, tmp_path, launcher):
    assert remote.get("/").status_code == 200
    assert remote.get("/items").status_code == 200
    r = remote.post("/items/1/delete", headers={"Origin": "https://attacker.example"})
    assert r.status_code == 403
    from arbiter.web.app import create_app
    app = create_app(db_path, tmp_path / "config.yaml", tmp_path / "data", launcher=launcher, selectors=SEL)
    assert TestClient(app, base_url="http://attacker.example").get("/").status_code == 400
    assert TestClient(app, base_url=BASE).get("/").status_code == 200


def test_same_origin_posts_work_through_listed_host(remote, s):
    item = milk(s)
    r = remote.post(f"/items/{item.id}/active", data={"active": "0"}, headers={"Origin": REMOTE, "Sec-Fetch-Site": "same-origin"},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/items/{item.id}"


def test_edge_actions_only_from_this_pc(remote, launcher, s):
    hdr = {"Origin": REMOTE}
    for path, data in (("/runs/start", {"store": "walmart"}), ("/login", {})):
        r = remote.post(path, data=data, headers=hdr)
        assert r.status_code == 403 and "Only from this PC" in r.text
    r = remote.post("/items/fetch", data={"amazon": "B00EXAMPL1", "walmart": "111"}, headers=hdr)
    assert r.status_code == 403 and "Only from this PC" in r.text
    assert launcher.runs == [] and launcher.logins == 0 and launcher.fetches == []
    # Entering details by hand opens no browser, so it still works remotely.
    r = remote.post("/items/fetch", data={"amazon": "B00EXAMPL1", "walmart": "111", "manual": "1"}, headers=hdr)
    assert r.status_code == 200 and 'name="sizes_ok"' in r.text


def test_edge_buttons_hidden_remotely(client, remote, s, settings):
    import json
    item = milk(s)
    run = make_run(s, status="partial")
    obs(s, run, item, "amazon", available=False, parse_warnings=json.dumps(["blocked"]))
    obs(s, run, item, "walmart", "4.50")
    evaluate_runs(s, settings)
    local_page, remote_page = client.get("/").text, remote.get("/").text
    assert "Read in Edge" in local_page and "Open browser profile" in local_page
    assert 'hx-post="/runs/start"' in local_page and 'hx-post="/login"' in local_page
    assert "Read in Edge" not in remote_page and "Open browser profile" not in remote_page
    assert 'hx-post="/runs/start"' not in remote_page and 'hx-post="/login"' not in remote_page
    assert "only offered on the PC" in remote_page and "Compare two files" in remote_page
    assert "Fetch details" in client.get("/items/new").text
    new_remote = remote.get("/items/new").text
    assert "Fetch details" not in new_remote and "Enter details by hand" in new_remote


# ---- Favicon (2026-12-19) ---------------------------------------------------------------

def test_favicon_served_and_linked(client, remote):
    import struct
    for c in (client, remote):
        ico = c.get("/favicon.ico")
        assert ico.status_code == 200 and ico.headers["content-type"] == "image/x-icon"
        reserved, kind, count = struct.unpack("<HHH", ico.content[:6])
        assert (reserved, kind, count) == (0, 1, 3)
        sizes = {ico.content[6 + 16 * i] for i in range(count)}
        assert sizes == {16, 32, 48}
        svg = c.get("/static/favicon.svg")
        assert svg.status_code == 200 and svg.headers["content-type"].startswith("image/svg+xml")
        touch = c.get("/apple-touch-icon.png")
        assert touch.status_code == 200 and touch.content[:8] == b"\x89PNG\r\n\x1a\n"
        html = c.get("/").text
        assert '<link rel="icon" href="/favicon.ico"' in html
        assert '<link rel="icon" href="/static/favicon.svg" type="image/svg+xml">' in html
        assert '<link rel="apple-touch-icon" href="/apple-touch-icon.png">' in html


def test_favicon_refused_on_unknown_host(db_path, tmp_path, launcher):
    from arbiter.web.app import create_app
    cfg = tmp_path / "config.yaml"
    cfg.write_text("{}\n")
    app = create_app(db_path, cfg, tmp_path / "data", launcher=launcher, selectors=SEL)
    assert TestClient(app, base_url="http://attacker.example").get("/favicon.ico").status_code == 400
