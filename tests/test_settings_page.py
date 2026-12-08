"""Settings page (config.yaml editing that keeps comments), item price chart and review sparklines."""
from datetime import datetime, timedelta
from decimal import Decimal

from arbiter import settings_file as sf
from arbiter.config import Settings, load_settings
from arbiter.db.models import Evaluation
from arbiter.evaluate import evaluate_runs
from arbiter.web.charts import sparkline_svg
from tests.conftest import D
from tests.test_evaluate import make_run, obs
from tests.test_web import client, launcher, milk, s  # noqa: F401  (fixtures)

CONFIG = (
    "cashback:\r\n"
    "  amazon: 0.05\r\n"
    "  walmart: 0.02625\r\n"
    "\r\n"
    "browser:\r\n"
    "  page_delay_sec: [6, 15]\r\n"
    "\r\n"
    "sanity:\r\n"
    "  max_price_jump: 0.50   # flag changes over 50% since last run\r\n"
    "\r\n"
    "walmart:\r\n"
    "  # One Walmart List holding every tracked item.\r\n"
    '  list_url: "https://www.walmart.com/lists/WL/abc"\r\n'
    "  export_dir: null\r\n"
)


def form_of(settings: Settings, **changes) -> dict[str, list[str]]:
    """The settings form as the browser posts it, with some fields changed."""
    values = sf.form_values(settings)
    values.update(changes)
    out = []
    for f in sf.fields():
        v = values[f.name]
        if f.kind == "bool":
            if v:
                out.append((f.name, "1"))
        elif f.kind in ("range", "choices"):
            out += [(f.name, str(x)) for x in v]
        else:
            out.append((f.name, "" if v is None else str(v)))
    form: dict[str, list[str]] = {}
    for k, v in out:
        form.setdefault(k, []).append(v)
    return form


def test_write_keeps_comments_line_endings_and_untouched_values(tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_bytes(CONFIG.encode())
    new = load_settings(cfg).model_copy(deep=True)
    new.cashback.walmart = Decimal("0.03")
    new.browser.page_delay_sec = [5.0, 12.5]
    new.walmart.export_dir = "D:/Exports"
    changed = sf.write_settings(cfg, new)
    assert {f.name for f in changed} == {"cashback.walmart", "browser.page_delay_sec", "walmart.export_dir"}
    text = cfg.read_bytes().decode()
    assert "\r\n" in text and "\n" not in text.replace("\r\n", "")
    assert "  walmart: 0.03\r\n" in text and "  amazon: 0.05\r\n" in text
    assert "page_delay_sec: [5, 12.5]" in text
    assert "max_price_jump: 0.50   # flag changes over 50% since last run" in text
    assert "# One Walmart List holding every tracked item." in text
    assert '"https://www.walmart.com/lists/WL/abc"' in text
    assert "export_dir: D:/Exports" in text
    loaded = load_settings(cfg)
    assert loaded.cashback.walmart == D("0.03") and loaded.history.min_obs == 8  # absent section: default
    assert sf.write_settings(cfg, loaded) == []


def test_untouched_null_stays_null(tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_bytes(CONFIG.encode())
    new = load_settings(cfg).model_copy(deep=True)
    new.history.min_obs = 9
    sf.write_settings(cfg, new)
    assert "  export_dir: null\r\n" in cfg.read_bytes().decode()


def test_write_adds_missing_section(tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("{}\n")
    new = Settings()
    new.history.min_obs = 10
    sf.write_settings(cfg, new)
    assert load_settings(cfg).history.min_obs == 10


def test_settings_page_lists_every_field(client):  # noqa: F811
    r = client.get("/settings")
    assert r.status_code == 200
    for f in sf.fields():
        assert f'name="{f.name}"' in r.text, f.name
    assert r.text.count("Reset to default") >= len(sf.fields())


def test_save_valid_and_invalid(client, tmp_path):  # noqa: F811
    cfg = tmp_path / "config.yaml"
    cfg.write_bytes(CONFIG.encode())
    current = load_settings(cfg)

    r = client.post("/settings", data=form_of(current, **{"tiers.buy_edge": "0.05"}), follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/settings?saved=1&reeval=1"
    assert load_settings(cfg).tiers.buy_edge == D("0.05")
    page = client.get(r.headers["location"]).text
    assert "Re-evaluate all runs" in page and "Saved 1 change" in page

    # A change that does not touch evaluations does not offer re-evaluation.
    r = client.post("/settings", data=form_of(load_settings(cfg), **{"minimums.amazon": "30"}), follow_redirects=False)
    assert r.headers["location"] == "/settings?saved=1&reeval=0"

    before = cfg.read_bytes()
    r = client.post("/settings", data=form_of(load_settings(cfg), **{"history.great_pct": "0.7", "history.high_pct": "0.5",
                                                                     "schedule.daily_at": "25:00",
                                                                     "web.host": "0.0.0.0"}))
    assert r.status_code == 400
    assert "must not exceed 1" in r.text and "Not saved" in r.text
    assert 'value="25:00"' in r.text  # what was typed is shown again
    assert cfg.read_bytes() == before


def test_reevaluate_button(client, s, tmp_path, settings):  # noqa: F811
    item = milk(s)
    run = make_run(s)
    obs(s, run, item, "amazon", "4.00")
    evaluate_runs(s, settings)
    r = client.post("/settings/reevaluate", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/settings?reevaluated=1"


def test_item_chart_and_review_sparkline(client, s, settings):  # noqa: F811
    item = milk(s)
    for day, (a, w) in enumerate([("4.00", "4.50"), ("4.20", None), ("3.90", "4.40")]):
        run = make_run(s, day=day)
        obs(s, run, item, "amazon", a)
        if w:
            obs(s, run, item, "walmart", w)
    evaluate_runs(s, settings)
    page = client.get(f"/items/{item.id}").text
    assert "/static/chart.umd.min.js" in page and 'id="price-chart"' in page
    assert '"walmart": [{"x": ' in page and '"y": null' in page  # the run without Walmart is a gap
    review = client.get("/").text
    assert '<svg class="spark"' in review and "Last 90 days: 3 prices" in review


def test_sparkline_geometry():
    t = datetime(2026, 12, 1)
    svg = sparkline_svg([(t, D("3.00")), (t + timedelta(days=1), D("4.00")), (t + timedelta(days=3), D("3.50"))], "oz")
    assert 'points="3.0,19.0 29.0,3.0 81.0,11.0"' in svg
    assert 'cx="81.0" cy="11.0"' in svg
    assert "3.00¢ to 4.00¢ per oz; this run 3.50¢" in svg
    flat = sparkline_svg([(t, D("2")), (t + timedelta(days=1), D("2"))], "ct")
    assert 'cy="11.0"' in flat  # a flat series runs through the middle
    assert "<polyline" not in sparkline_svg([(t, D("2"))], "ct")  # one point: just the dot
    assert sparkline_svg([], "oz") == ""


def test_item_page_shows_all_time_low(client, s, settings):  # noqa: F811
    item = milk(s)
    for day, price in enumerate(["4.00", "4.20"]):
        run = make_run(s, day=day)
        obs(s, run, item, "amazon", price)
    evaluate_runs(s, settings)
    assert "All-time low" not in client.get(f"/items/{item.id}").text  # 4.20 is above the past 4.00
    run = make_run(s, day=2)
    obs(s, run, item, "amazon", "3.80")
    evaluate_runs(s, settings)
    assert "All-time low" in client.get(f"/items/{item.id}").text
