"""Phase 5: adding the user's Walmart export to the morning's Amazon-only run, and the pickup."""
import json
import os
import time
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from arbiter.attach import (
    ATTACHED, FAILED, IGNORED, AttachError, attach_walmart, export_events, is_waiting, waiting_run,
)
from arbiter.db import make_engine
from arbiter.db.models import Evaluation, Observation, Run, utcnow
from arbiter.exports import ExportWatcher
from arbiter.runlog import RunLog
from tests.conftest import D, add_pair, opt

TODAY = date.today().isoformat()


def export_text(rows):
    lines = ["Walmart ID\tProduct Name\tPrice\tStock Status\tWalmart Cash"]
    lines += [f"{wid}\t{name}\t{price}\tIn Stock\t—" for wid, name, price in rows]
    return "\n".join(lines) + "\n"


@pytest.fixture
def items(session):
    milk = add_pair(session, name="Milk", amazon_asin="B00EXAMPL1", walmart_item_id="111",
                    amazon_size=D(128), walmart_size=D(128), size_unit="fl_oz")
    eggs = add_pair(session, name="Eggs", amazon_asin="B00EXAMPL2", walmart_item_id="222",
                    amazon_size=D(12), walmart_size=D(12), size_unit="count")
    return milk, eggs


GOOD = export_text([("111", "Great Value Whole Milk, 128 fl oz", "$3.00"),
                    ("222", "Great Value Large Eggs, 12 count", "$2.00")])


def amazon_run(session, items, data_dir, minutes_ago=30, status="completed", trigger="schedule"):
    started = utcnow() - timedelta(minutes=minutes_ago)
    run = Run(trigger=trigger, status=status, started_at=started,
              finished_at=started + timedelta(minutes=20) if status != "running" else None)
    session.add(run)
    session.commit()
    for p in items:
        o = opt(p, "amazon")
        session.add(Observation(run_id=run.id, option_id=o.id, store="amazon", available=True,
                                list_price=D("4.00")))
    session.commit()
    RunLog(data_dir / "logs" / f"run-{run.id}.jsonl").event(
        "run_started", run_id=run.id, trigger=trigger, items=[p.id for p in items], stores=["amazon"])
    return run


def walmart_obs(session, run_id):
    return list(session.scalars(select(Observation).where(Observation.run_id == run_id,
                                                          Observation.store == "walmart")))


# ---- attach_walmart -------------------------------------------------------------------

def test_attach_adds_walmart_and_evaluates(session, settings, items, tmp_path):
    run = amazon_run(session, items, tmp_path)
    assert is_waiting(session, run) and waiting_run(session).id == run.id
    res = attach_walmart(session, settings, run.id, GOOD, f"Walmart-List-{TODAY}_06-40-00.tsv", tmp_path)
    assert res.walmart.read == 2 and res.saved.exists() and res.saved.parent == tmp_path / "uploads"
    assert {o.list_price for o in walmart_obs(session, run.id)} == {D("3.00"), D("2.00")}
    evals = session.scalars(select(Evaluation).where(Evaluation.run_id == run.id)).all()
    assert len(evals) == 2 and all(e.winner == "walmart" for e in evals)
    assert res.strong_buys + res.buys == sum(e.cross_tier in ("strong_buy", "buy") for e in evals)
    assert not is_waiting(session, run) and waiting_run(session) is None
    assert session.get(Run, run.id).status == "completed"
    [ev] = export_events(tmp_path, run.id)
    assert ev["event"] == ATTACHED and ev["file"].startswith("Walmart-List-")


def test_only_first_export_is_used(session, settings, items, tmp_path):
    run = amazon_run(session, items, tmp_path)
    attach_walmart(session, settings, run.id, GOOD, "Walmart-List-a.tsv", tmp_path)
    with pytest.raises(AttachError, match="already has Walmart prices"):
        attach_walmart(session, settings, run.id, GOOD, "Walmart-List-b.tsv", tmp_path)
    assert len(walmart_obs(session, run.id)) == 2


def test_attach_refuses_running_run_and_bad_file(session, settings, items, tmp_path):
    running = amazon_run(session, items, tmp_path, status="running")
    with pytest.raises(AttachError, match="running"):
        attach_walmart(session, settings, running.id, GOOD, "Walmart-List-a.tsv", tmp_path)
    running.status = "completed"
    session.commit()
    with pytest.raises(AttachError, match="Walmart list file"):
        attach_walmart(session, settings, running.id, "Name\tPrice\nMilk\t$4\n", "x.tsv", tmp_path)
    assert walmart_obs(session, running.id) == [] and not (tmp_path / "uploads").exists()


def test_missing_items_and_warnings_go_to_the_summary(session, settings, items, tmp_path):
    run = amazon_run(session, items, tmp_path)
    res = attach_walmart(session, settings, run.id, export_text([("111", "Milk, 128 fl oz", "$3.00")]),
                         "Walmart-List-2020-01-01.tsv", tmp_path)
    assert res.walmart.failed == 1
    summary = session.get(Run, run.id).error_summary
    assert "not on the Walmart list" in summary and "dated 2020-01-01" in summary


def test_waiting_run_is_today_only_and_needs_amazon(session, items, tmp_path):
    old = amazon_run(session, items, tmp_path, minutes_ago=60 * 24 * 3)
    assert waiting_run(session) is None and is_waiting(session, old)
    empty = Run(trigger="manual", status="completed", started_at=utcnow())
    session.add(empty)
    session.commit()
    assert waiting_run(session) is None


# ---- the pickup -----------------------------------------------------------------------

@pytest.fixture
def watcher_env(db_path, tmp_path, session):
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    cfg = tmp_path / "config.yaml"
    cfg.write_text(f"walmart:\n  export_dir: '{downloads.as_posix()}'\n")
    toasts = []
    w = ExportWatcher(sessionmaker(make_engine(db_path), expire_on_commit=False), cfg, tmp_path,
                      notify=lambda *a: toasts.append(a) or True, settle=-1)  # file times can run ~15 ms ahead of time.time()
    return w, downloads, toasts


def save_export(folder, name, text=GOOD, mtime=None):
    p = folder / name
    p.write_text(text, encoding="utf-8")
    if mtime is not None:
        os.utime(p, (mtime, mtime))
    return p


def test_pickup_adds_new_export_and_toasts(session, items, tmp_path, watcher_env):
    w, downloads, toasts = watcher_env
    run = amazon_run(session, items, tmp_path)
    save_export(downloads, f"Walmart-List-{TODAY}_06-40-00.tsv")
    assert w.poll_once() == [f"Walmart-List-{TODAY}_06-40-00.tsv: added to run {run.id}"]
    session.expire_all()
    assert len(walmart_obs(session, run.id)) == 2
    [(title, body, url)] = toasts
    assert title.startswith("Review ready:") and url == "http://127.0.0.1:8765/"
    assert w.poll_once() == []  # handled once


def test_pickup_ignores_files_saved_before_the_run(session, items, tmp_path, watcher_env):
    w, downloads, toasts = watcher_env
    run = amazon_run(session, items, tmp_path, minutes_ago=30)
    save_export(downloads, "Walmart-List-old.tsv", mtime=time.time() - 3600)
    save_export(downloads, "Other-file.tsv")
    assert w.poll_once() == [] and toasts == []
    session.expire_all()
    assert walmart_obs(session, run.id) == [] and export_events(tmp_path, run.id) == []


def test_pickup_waits_while_a_run_is_in_progress(session, items, tmp_path, watcher_env):
    w, downloads, _ = watcher_env
    run = amazon_run(session, items, tmp_path, status="running")
    save_export(downloads, "Walmart-List-x.tsv")
    assert w.poll_once() == []
    run.status, run.finished_at = "completed", utcnow()
    session.commit()
    assert w.poll_once() == [f"Walmart-List-x.tsv: added to run {run.id}"]


def test_later_export_starts_a_new_complete_run(session, items, tmp_path, watcher_env):
    # Approved 2026-12-12: a later Walmart export starts a new run with the Amazon prices copied
    # from today's latest run that has them; the first run is left as it was.
    w, downloads, toasts = watcher_env
    run = amazon_run(session, items, tmp_path)
    first = save_export(downloads, "Walmart-List-1.tsv", mtime=time.time() - 60)
    w.poll_once()
    save_export(downloads, "Walmart-List-2.tsv", text=export_text([("111", "Milk, 128 fl oz", "$9.99")]))
    [line] = w.poll_once()
    assert line.startswith("Walmart-List-2.tsv: started run ") and line.endswith(f"(Amazon copied from run {run.id})")
    new_id = int(line.split("started run ")[1].split(" ")[0])
    session.expire_all()
    assert {o.list_price for o in walmart_obs(session, run.id)} == {D("3.00"), D("2.00")}
    assert {o.list_price for o in walmart_obs(session, new_id)} == {D("9.99"), None}  # eggs not in this file
    amazon = session.scalars(select(Observation).where(Observation.run_id == new_id,
                                                       Observation.store == "amazon")).all()
    assert {o.list_price for o in amazon} == {D("4.00")} and len(amazon) == 2
    kinds = [(e["store"], e["kind"]) for e in export_events(tmp_path, new_id)]
    assert kinds == [("walmart", "attached"), ("amazon", "copied")]
    assert len(toasts) == 2  # review ready for each complete run
    # A restart sees both files again: neither is used twice.
    w.handled.clear()
    assert w.poll_once() == [] and len(session.scalars(select(Run)).all()) == 2
    assert first.exists()

def test_bad_export_is_logged_on_the_run(session, items, tmp_path, watcher_env):
    w, downloads, toasts = watcher_env
    run = amazon_run(session, items, tmp_path)
    save_export(downloads, "Walmart-List-bad.tsv", text="hello\n")
    [msg] = w.poll_once()
    assert "not used" in msg and toasts == []
    [ev] = export_events(tmp_path, run.id)
    assert ev["event"] == FAILED and "Walmart-List-bad.tsv" == ev["file"]
    # The next good export still goes in.
    save_export(downloads, "Walmart-List-good.tsv")
    assert w.poll_once() == [f"Walmart-List-good.tsv: added to run {run.id}"]


def test_missing_folder_is_reported(tmp_path, db_path, session):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(f"walmart:\n  export_dir: '{(tmp_path / 'nope').as_posix()}'\n")
    w = ExportWatcher(sessionmaker(make_engine(db_path)), cfg, tmp_path, notify=None)
    assert w.poll_once() == [] and "does not exist" in w.problem


def test_watcher_thread_starts_and_stops(tmp_path, db_path, session, watcher_env):
    w, _, _ = watcher_env
    w.interval = 0.05
    w.start()
    time.sleep(0.2)
    w.stop()
    assert not w._thread.is_alive() and w.problem is None


# ---- CLI --------------------------------------------------------------------------------

def test_cli_attach_walmart(session, items, tmp_path, db_path, monkeypatch):
    from typer.testing import CliRunner

    import arbiter.notify as notify
    from arbiter.cli import app

    shown = []
    monkeypatch.setattr(notify, "toast", lambda *a: shown.append(a) or True)
    f = save_export(tmp_path, f"Walmart-List-{TODAY}_07-00-00.tsv")
    cfg = tmp_path / "config.yaml"
    cfg.write_text("{}\n")
    args = ["attach-walmart", str(f), "--db", str(db_path), "--config", str(cfg), "--data-dir", str(tmp_path)]
    r = CliRunner().invoke(app, args)
    assert r.exit_code == 1 and "No run started today is waiting" in r.output
    run = amazon_run(session, items, tmp_path)
    r = CliRunner().invoke(app, args)
    assert r.exit_code == 0, r.output
    assert f"to run {run.id}: 2 read" in r.output and shown and shown[0][0].startswith("Review ready")
    r = CliRunner().invoke(app, args + ["--run", str(run.id)])
    assert r.exit_code == 1 and "already has Walmart prices" in r.output


# ---- copying Walmart prices from another run -------------------------------------------

def test_copy_walmart_from_another_run(session, settings, items, tmp_path):
    from arbiter.attach import COPIED, copy_walmart, walmart_sources

    first = amazon_run(session, items, tmp_path, minutes_ago=60)
    attach_walmart(session, settings, first.id, GOOD, "Walmart-List-a.tsv", tmp_path)
    second = amazon_run(session, items, tmp_path, minutes_ago=10, trigger="manual")
    assert [r.id for r, n in walmart_sources(session, second)] == [first.id]
    assert walmart_sources(session, first) == []  # the second run has no Walmart prices to give
    before = {o.option_id: o for o in walmart_obs(session, first.id)}

    res = copy_walmart(session, settings, second.id, first.id, tmp_path)
    assert res.walmart.read == 2 and res.saved is None
    copies = walmart_obs(session, second.id)
    assert {o.option_id: (o.list_price, o.scraped_at) for o in copies} == \
        {k: (o.list_price, o.scraped_at) for k, o in before.items()}
    assert len(walmart_obs(session, first.id)) == 2  # the source keeps its prices
    evals = session.scalars(select(Evaluation).where(Evaluation.run_id == second.id)).all()
    assert len(evals) == 2 and all(e.winner == "walmart" for e in evals)
    assert not is_waiting(session, second)
    [ev] = export_events(tmp_path, second.id)
    assert ev["event"] == COPIED and ev["from_run"] == first.id and ev["copied"] == 2


def test_copy_walmart_refusals(session, settings, items, tmp_path):
    from arbiter.attach import copy_walmart

    first = amazon_run(session, items, tmp_path, minutes_ago=60)
    second = amazon_run(session, items, tmp_path, minutes_ago=10)
    with pytest.raises(AttachError, match="has no Walmart prices"):
        copy_walmart(session, settings, second.id, first.id, tmp_path)
    with pytest.raises(AttachError, match="different run"):
        copy_walmart(session, settings, second.id, second.id, tmp_path)
    with pytest.raises(AttachError, match="no run with id 999"):
        copy_walmart(session, settings, second.id, 999, tmp_path)
    attach_walmart(session, settings, first.id, GOOD, "Walmart-List-a.tsv", tmp_path)
    copy_walmart(session, settings, second.id, first.id, tmp_path)
    with pytest.raises(AttachError, match="already has Walmart prices"):
        copy_walmart(session, settings, second.id, first.id, tmp_path)
    # Only the items the target run covered are copied.
    milk, eggs = items
    third = amazon_run(session, [milk], tmp_path, minutes_ago=5)
    res = copy_walmart(session, settings, third.id, first.id, tmp_path)
    assert res.walmart.read == 1 and [o.option_id for o in walmart_obs(session, third.id)] == [opt(milk, "walmart").id]
