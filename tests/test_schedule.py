"""Phase 5: the scheduled run's blocked retry, its toasts, and the Windows scheduled tasks."""
import json
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
from sqlalchemy import select

from arbiter import scheduler
from arbiter.config import Settings
from arbiter.db.models import Evaluation, Observation, Option, Run
from arbiter.notify import amazon_ready_text, review_ready_text, signed_out_text
from arbiter.pricecheck import BLOCKED_NOTE, STATUS_MESSAGES, blocked_count, retry_blocked
from arbiter.stores.base import Blocked
from tests.conftest import D, add_pair, opt
from tests.test_pricecheck import FAST, FakeAdapter, offer


@contextmanager
def fake_browser(*a, **k):
    class Ctx:
        pages = [None]
    yield Ctx()


@pytest.fixture
def items(session):
    return [add_pair(session, name=f"Item {i}", amazon_asin=f"B00EXAMPL{i}", walmart_item_id=str(i),
                     amazon_size=D(16), walmart_size=D(16), size_unit="oz") for i in range(1, 5)]


def blocked_run(session, items, blocked_from=2):
    """Items before `blocked_from` were read; the rest were stopped by a bot check."""
    run = Run(trigger="schedule", status="partial",
              error_summary=STATUS_MESSAGES["blocked"].format(Store="Amazon", store="amazon"))
    session.add(run)
    session.commit()
    for i, p in enumerate(items):
        o = opt(p, "amazon")
        if i < blocked_from:
            session.add(Observation(run_id=run.id, option_id=o.id, store="amazon", available=True,
                                    list_price=D("3.00"), raw_size_text="16 oz"))
        else:
            session.add(Observation(run_id=run.id, option_id=o.id, store="amazon", available=False,
                                    parse_warnings=BLOCKED_NOTE))
    session.commit()
    return run


def retry(session, run, script, tmp_path):
    adapter = FakeAdapter("amazon", script)
    res = retry_blocked(session, Settings(browser=FAST), {"amazon": {}}, run.id, data_dir=tmp_path,
                        open_browser=fake_browser, adapter_factory=lambda page, sel, rng: adapter)
    return res, adapter


def run_obs(session, run_id):
    return {session.get(Option, o.option_id).product_id: o
            for o in session.scalars(select(Observation).where(Observation.run_id == run_id))}


def test_retry_reads_only_blocked_items_in_the_same_run(session, items, tmp_path):
    run = blocked_run(session, items)
    assert blocked_count(session, run.id, "amazon") == 2
    res, adapter = retry(session, run, {p.id: [offer("2.50")] for p in items[2:]}, tmp_path)
    assert res.status == "ok" and sorted(adapter.calls) == [p.id for p in items[2:]]
    obs = run_obs(session, run.id)
    assert len(session.scalars(select(Observation).where(Observation.run_id == run.id)).all()) == 4
    assert all(o.available for o in obs.values()) and blocked_count(session, run.id, "amazon") == 0
    run = session.get(Run, run.id)
    assert run.status == "completed" and run.error_summary is None and run.finished_at is not None
    assert len(session.scalars(select(Evaluation).where(Evaluation.run_id == run.id)).all()) == 4
    log = [json.loads(line)["event"] for line in (tmp_path / "logs" / f"run-{run.id}.jsonl").open()]
    assert log[0] == "store_retry" and "run_finished" in log


def test_retry_blocked_again_keeps_the_banner(session, items, tmp_path):
    run = blocked_run(session, items)
    res, adapter = retry(session, run, {p.id: [Blocked("robot check")] for p in items[2:]}, tmp_path)
    assert res.status == "blocked" and len(adapter.calls) == 1  # stops at the first block
    run = session.get(Run, run.id)
    assert run.status == "partial" and "blocked by a bot check" in run.error_summary
    assert blocked_count(session, run.id, "amazon") == 2  # new "blocked" rows replaced the old ones
    assert len(session.scalars(select(Observation).where(Observation.run_id == run.id)).all()) == 4


def test_retry_with_nothing_blocked_does_nothing(session, items, tmp_path):
    run = blocked_run(session, items, blocked_from=4)
    res, adapter = retry(session, run, {}, tmp_path)
    assert res is None and adapter.calls == []


def test_retry_crash_restores_the_run(session, items, tmp_path):
    run = blocked_run(session, items)

    @contextmanager
    def broken(*a, **k):
        raise RuntimeError("Edge did not start")
        yield

    with pytest.raises(RuntimeError):
        retry_blocked(session, Settings(browser=FAST), {"amazon": {}}, run.id, data_dir=tmp_path,
                      open_browser=broken, adapter_factory=lambda *a: None)
    run = session.get(Run, run.id)
    assert run.status == "partial" and "retry failed" in run.error_summary
    assert blocked_count(session, run.id, "amazon") == 2


# ---- the `run` command's scheduled flow ---------------------------------------------

def test_scheduled_run_retries_once_then_toasts(session, items, tmp_path, db_path, monkeypatch):
    from typer.testing import CliRunner

    import arbiter.cli as cli
    import arbiter.notify as notify
    import arbiter.pricecheck as pricecheck
    from arbiter.pricecheck import RunResult, StoreResult

    run = blocked_run(session, items)
    toasts, sleeps, retries = [], [], []
    monkeypatch.setattr(notify, "toast", lambda *a: toasts.append(a) or True)
    monkeypatch.setattr("time.sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(pricecheck, "run_price_check", lambda s, *a, **k: RunResult(
        run.id, "partial", [StoreResult("amazon", status="blocked")], run.error_summary))
    monkeypatch.setattr(cli, "DATA_DIR_DEFAULT", tmp_path)
    monkeypatch.setattr("arbiter.backup.backup_before_run", lambda db: tmp_path / "b.db")

    def fake_retry(s, settings, sel, run_id, store, **kw):
        retries.append((run_id, store))
        for o in s.scalars(select(Observation).where(Observation.run_id == run_id)):
            o.available, o.parse_warnings, o.list_price = True, None, D("2.00")
        r = s.get(Run, run_id)
        r.status, r.error_summary = "completed", None
        s.commit()
        return StoreResult("amazon")
    monkeypatch.setattr(pricecheck, "retry_blocked", fake_retry)
    monkeypatch.setattr("arbiter.runlock.DEFAULT_LOCK", tmp_path / "run.lock")
    cfg = tmp_path / "config.yaml"
    cfg.write_text("schedule:\n  blocked_retry_min: 20\n")
    r = CliRunner().invoke(cli.app, ["run", "--store", "amazon", "--trigger", "schedule",
                                     "--db", str(db_path), "--config", str(cfg)])
    assert r.exit_code == 0, r.output
    assert sleeps == [20 * 60] and retries == [(run.id, "amazon")]
    assert toasts == [(*amazon_ready_text(0), "http://127.0.0.1:8765/")]


def test_manual_run_does_not_retry(session, items, tmp_path, db_path, monkeypatch):
    from typer.testing import CliRunner

    import arbiter.cli as cli
    import arbiter.notify as notify
    import arbiter.pricecheck as pricecheck
    from arbiter.pricecheck import RunResult, StoreResult

    run = blocked_run(session, items)
    for o in session.scalars(select(Observation).where(Observation.run_id == run.id,
                                                       Observation.parse_warnings == BLOCKED_NOTE)):
        o.parse_warnings = json.dumps(["signed out"])
    session.commit()
    toasts = []
    monkeypatch.setattr(notify, "toast", lambda *a: toasts.append(a) or True)
    monkeypatch.setattr("time.sleep", lambda s: pytest.fail("a manual run must not wait for a retry"))
    monkeypatch.setattr(pricecheck, "run_price_check", lambda s, *a, **k: RunResult(
        run.id, "partial", [StoreResult("amazon", status="signed_out")], None))
    monkeypatch.setattr("arbiter.backup.backup_before_run", lambda db: tmp_path / "b.db")
    monkeypatch.setattr("arbiter.runlock.DEFAULT_LOCK", tmp_path / "run.lock")
    cfg = tmp_path / "config.yaml"
    cfg.write_text("{}\n")
    r = CliRunner().invoke(cli.app, ["run", "--store", "amazon", "--db", str(db_path), "--config", str(cfg)])
    assert r.exit_code == 2
    assert toasts == [(*signed_out_text(["amazon"]), "http://127.0.0.1:8765/")]  # no "Amazon ready" for manual


def test_toast_texts():
    assert amazon_ready_text(0)[0] == "Amazon prices ready (Amazon blocked: 0)"
    assert "Export your Walmart list" in amazon_ready_text(3)[1]
    assert review_ready_text(3, 5)[0] == "Review ready: 3 Strong Buys, 5 Buys"
    assert review_ready_text(1, 1)[0] == "Review ready: 1 Strong Buy, 1 Buy"
    assert signed_out_text(["amazon", "walmart"])[0] == "Amazon and Walmart are signed out"


# ---- scheduled tasks ------------------------------------------------------------------

NS = {"t": scheduler.NS}


def plan(tmp_path, daily_at="06:00"):
    return scheduler.install_plan(Settings.model_validate({"schedule": {"daily_at": daily_at}}),
                                  user="PC\\someone", python=Path(r"C:\proj\.venv\Scripts\pythonw.exe"),
                                  project=Path(r"C:\proj"), out_dir=tmp_path, today=date(2026, 12, 8))


def test_price_check_task(tmp_path):
    check, web, _ = plan(tmp_path, "06:15")
    assert check.name == "Arbiter price check" and web.name == "Arbiter web app"
    x = ET.fromstring(check.xml.split("\n", 1)[1])
    assert x.find("t:Triggers/t:CalendarTrigger/t:StartBoundary", NS).text == "2026-12-08T06:15:00"
    assert x.find("t:Triggers/t:CalendarTrigger/t:ScheduleByDay/t:DaysInterval", NS).text == "1"
    assert x.find("t:Principals/t:Principal/t:LogonType", NS).text == "InteractiveToken"  # only when logged on
    assert x.find("t:Actions/t:Exec/t:Arguments", NS).text == "-m arbiter.cli run --store amazon --trigger schedule"
    assert x.find("t:Actions/t:Exec/t:Command", NS).text.endswith("pythonw.exe")
    assert x.find("t:Actions/t:Exec/t:WorkingDirectory", NS).text == r"C:\proj"
    assert x.find("t:Settings/t:DisallowStartIfOnBatteries", NS).text == "false"
    assert x.find("t:Settings/t:ExecutionTimeLimit", NS).text == "PT3H"
    assert x.find("t:Settings/t:Enabled", NS).text == "false"  # schedule.amazon_read is off by default
    on = scheduler.install_plan(Settings.model_validate({"schedule": {"amazon_read": True}}), user="u",
                                python=Path("p"), project=Path("c"), out_dir=tmp_path)[0]
    assert ET.fromstring(on.xml.split("\n", 1)[1]).find("t:Settings/t:Enabled", NS).text == "true"


def test_slot_check_task(tmp_path):
    *_, slots = plan(tmp_path)
    assert slots.name == "Arbiter slot check"
    x = ET.fromstring(slots.xml.split("\n", 1)[1])
    assert x.find("t:RegistrationInfo/t:Author", NS).text == "_Nick"
    starts = [e.text for e in x.findall("t:Triggers/t:CalendarTrigger/t:StartBoundary", NS)]
    assert starts[0] == "2026-12-08T00:00:00" and starts[-1] == "2026-12-08T23:00:00" and len(starts) == 16
    assert x.find("t:Actions/t:Exec/t:Arguments", NS).text == "-m arbiter.cli slots check"
    assert x.find("t:Settings/t:Enabled", NS).text == "true"
    off = scheduler.install_plan(Settings.model_validate({"slots": {"enabled": False}}), user="u",
                                 python=Path("p"), project=Path("c"), out_dir=tmp_path)
    assert [t.name for t in off] == ["Arbiter price check", "Arbiter web app"]


def test_amazon_export_task(tmp_path):
    s = Settings.model_validate({
        "amazon": {"list_url": "https://www.amazon.com/hz/wishlist/ls/34INCZ1HCAGON", "export_at": "07:05"},
    })
    tasks = scheduler.install_plan(s, user="PC\\someone", python=Path(r"C:\proj\.venv\Scripts\pythonw.exe"),
                                   project=Path(r"C:\proj"), out_dir=tmp_path, today=date(2026, 12, 17))
    exp = [t for t in tasks if t.name == "Arbiter amazon export"]
    assert len(exp) == 1
    x = ET.fromstring(exp[0].xml.split("\n", 1)[1])
    assert x.find("t:RegistrationInfo/t:Author", NS).text == "_Nick"
    assert x.find("t:Triggers/t:CalendarTrigger/t:StartBoundary", NS).text == "2026-12-17T07:05:00"
    assert x.find("t:Actions/t:Exec/t:Arguments", NS).text == "-m arbiter.cli export-amazon"
    assert x.find("t:Settings/t:Enabled", NS).text == "true"
    off = scheduler.install_plan(
        Settings.model_validate({"amazon": {"list_url": "https://www.amazon.com/hz/wishlist/ls/34INCZ1HCAGON",
                                            "export_enabled": False}}),
        user="u", python=Path("p"), project=Path("c"), out_dir=tmp_path,
    )
    assert "Arbiter amazon export" not in [t.name for t in off]


def test_walmart_export_task(tmp_path):
    s = Settings.model_validate({
        "walmart": {
            "list_url": "https://www.walmart.com/lists/WL/00000000-0000-0000-0000-000000000001",
            "export_times": ["04:15", "05:15", "06:15", "07:15"],
        },
    })
    tasks = scheduler.install_plan(s, user="PC\\someone", python=Path(r"C:\proj\.venv\Scripts\pythonw.exe"),
                                   project=Path(r"C:\proj"), out_dir=tmp_path, today=date(2026, 12, 21))
    exp = [t for t in tasks if t.name == "Arbiter walmart export"]
    assert len(exp) == 1
    x = ET.fromstring(exp[0].xml.split("\n", 1)[1])
    assert x.find("t:RegistrationInfo/t:Author", NS).text == "_Nick"
    starts = [e.text for e in x.findall("t:Triggers/t:CalendarTrigger/t:StartBoundary", NS)]
    assert starts == [
        "2026-12-21T04:15:00",
        "2026-12-21T05:15:00",
        "2026-12-21T06:15:00",
        "2026-12-21T07:15:00",
    ]
    assert x.find("t:Actions/t:Exec/t:Arguments", NS).text == "-m arbiter.cli export-walmart"
    assert x.find("t:Settings/t:Enabled", NS).text == "true"
    off = scheduler.install_plan(
        Settings.model_validate({"walmart": {"list_url": "https://www.walmart.com/lists/WL/00000000-0000-0000-0000-000000000001",
                                             "export_enabled": False}}),
        user="u", python=Path("p"), project=Path("c"), out_dir=tmp_path,
    )
    assert "Arbiter walmart export" not in [t.name for t in off]


def test_web_app_task(tmp_path):
    _, web, _ = plan(tmp_path)
    x = ET.fromstring(web.xml.split("\n", 1)[1])
    assert x.find("t:Triggers/t:LogonTrigger/t:UserId", NS).text == "PC\\someone"
    assert x.find("t:Actions/t:Exec/t:Arguments", NS).text == "-m arbiter.cli serve"
    assert x.find("t:Settings/t:ExecutionTimeLimit", NS).text == "PT0S"  # never stopped


def test_commands_and_xml_files(tmp_path):
    tasks = plan(tmp_path)
    assert scheduler.show(tasks[0].create_cmd()) == \
        f'schtasks /Create /TN "Arbiter price check" /XML {tmp_path / "price-check.xml"} /F'
    assert scheduler.delete_cmd("Arbiter web app") == ["schtasks", "/Delete", "/TN", "Arbiter web app", "/F"]
    scheduler.write_xml(tasks)
    raw = (tmp_path / "web-app.xml").read_bytes()
    assert raw[:2] == b"\xff\xfe"  # UTF-16 with BOM, as schtasks /XML wants
    assert "LogonTrigger" in raw.decode("utf-16")


def test_schedule_install_dry_run_changes_nothing(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from arbiter.cli import app

    monkeypatch.setattr(scheduler, "DATA_DIR", tmp_path)
    monkeypatch.setattr(scheduler, "run_schtasks", lambda cmd: pytest.fail("dry run ran schtasks"))
    cfg = tmp_path / "config.yaml"
    cfg.write_text("{}\n")
    r = CliRunner().invoke(app, ["schedule", "install", "--dry-run", "--config", str(cfg)])
    assert r.exit_code == 0, r.output
    assert 'schtasks /Create /TN "Arbiter price check"' in r.output and "Dry run" in r.output
    assert (tmp_path / "schedule" / "price-check.xml").exists()
