"""Add the user's Walmart List export to a run that read Amazon but not Walmart (Phase 5).

The scheduled run reads Amazon only; the user exports their Walmart List with the bookmarklet in
their own browser, and the export's prices are added to that run: no new run, no browser, Amazon
is not read again. Same parsing and rules as "Upload Walmart List and Run". Only the first export
for a run is used.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from arbiter.config import Settings
from arbiter.db.models import Evaluation, Observation, Run
from arbiter.evaluate import FINISHED, evaluate_run
from arbiter.pricecheck import DebugSaver, NoPacer, StoreResult, check_store_list, summarize
from arbiter.runlock import AlreadyRunning, RunLock
from arbiter.runlog import RunLog
from arbiter.stores.base import ParseError
from arbiter.stores.walmart_file import FileListAdapter, parse_walmart_list_file

ATTACHED = "walmart_attached"
COPIED = "walmart_copied"
IGNORED = "walmart_export_ignored"
FAILED = "walmart_export_failed"


class AttachError(Exception):
    pass


@dataclass
class AttachResult:
    run_id: int
    filename: str
    saved: Path | None
    walmart: StoreResult
    strong_buys: int = 0
    buys: int = 0
    warnings: list[str] = field(default_factory=list)


def log_path(data_dir: Path, run_id: int) -> Path:
    return Path(data_dir) / "logs" / f"run-{run_id}.jsonl"


def stores_read(session: Session, run_id: int) -> set[str]:
    return set(session.scalars(select(Observation.store).where(Observation.run_id == run_id).distinct()))


def is_waiting(session: Session, run: Run) -> bool:
    """A finished run that read Amazon but not Walmart."""
    return run.status in FINISHED and stores_read(session, run.id) == {"amazon"}


def local_day_bounds(day: date) -> tuple[datetime, datetime]:
    """A local calendar day as naive UTC times, the way run times are stored."""
    start = datetime.combine(day, datetime.min.time()).astimezone()
    return (start.astimezone(timezone.utc).replace(tzinfo=None),
            (start + timedelta(days=1)).astimezone(timezone.utc).replace(tzinfo=None))


def runs_started_on(session: Session, day: date | None = None) -> list[Run]:
    """Runs started on a local date (default today), latest first."""
    lo, hi = local_day_bounds(day or date.today())
    return list(session.scalars(
        select(Run).where(Run.started_at >= lo, Run.started_at < hi).order_by(Run.started_at.desc(), Run.id.desc())))


def waiting_run(session: Session, day: date | None = None) -> Run | None:
    """The latest run started today (local date) that is waiting for Walmart."""
    return next((r for r in runs_started_on(session, day) if is_waiting(session, r)), None)


def _run_items(data_dir: Path, run_id: int) -> list[int] | None:
    """The items (product ids) the run covered, from its log."""
    from arbiter.review import read_log

    for rec in read_log(log_path(data_dir, run_id)):
        if rec.get("event") == "run_started" and rec.get("items"):
            return [int(i) for i in rec["items"]]
    return None


def attach_walmart(session: Session, settings: Settings, run_id: int, text: str, filename: str,
                   data_dir: Path) -> AttachResult:
    """Add an export's Walmart prices to a waiting run and re-evaluate it.

    Raises AttachError (nothing changed) when the run cannot take it or the file is not an export."""
    from arbiter.items import tracked_options

    data_dir = Path(data_dir)
    try:
        lock = RunLock(data_dir / "attach.lock", what="Walmart export")
        lock.__enter__()
    except AlreadyRunning:
        raise AttachError("another Walmart export is being added right now; try again in a moment")
    try:
        run = session.get(Run, run_id)
        if run is None:
            raise AttachError(f"no run with id {run_id}")
        session.refresh(run)
        if run.status not in FINISHED:
            raise AttachError(f"run {run_id} is {run.status}; a Walmart export can be added once it has finished")
        read_stores = stores_read(session, run_id)
        if "walmart" in read_stores:
            raise AttachError(f"run {run_id} already has Walmart prices (only the first export for a run is used); "
                              "\"Upload Walmart List and Run\" starts a fresh run with this file")
        if "amazon" not in read_stores:
            raise AttachError(f"run {run_id} did not read Amazon")
        try:
            read = parse_walmart_list_file(text, filename)
        except ParseError as e:
            raise AttachError(f"Walmart list file {filename}: {e}")

        saved = data_dir / "uploads" / f"{datetime.now():%Y%m%dT%H%M%S}_{re.sub(r'[^A-Za-z0-9._-]', '_', filename)}"
        saved.parent.mkdir(parents=True, exist_ok=True)
        saved.write_text(text, encoding="utf-8")

        log = RunLog(log_path(data_dir, run_id))
        options = tracked_options(session, _run_items(data_dir, run_id), store="walmart")
        log.event(ATTACHED, file=filename, saved=saved.name, total=len(options))
        log.event("store_started", store="walmart", mode="file", file=filename, total=len(options))
        res = check_store_list(session, run_id, FileListAdapter(read), options, NoPacer(), log, DebugSaver(None))
        log.event("store_finished", store="walmart", status=res.status, read=res.read, unavailable=res.unavailable,
                  failed=res.failed, skipped=res.skipped, pages=0)
        _, msgs = summarize([res])
        if msgs:
            run.error_summary = "; ".join(x for x in (run.error_summary, msgs) if x)
        session.commit()
        try:
            evaluate_run(session, run_id, settings)
            log.event("run_evaluated", run_id=run_id)
        except Exception as e:  # keep the Walmart prices even if evaluation fails
            session.rollback()
            msg = f"evaluation failed: {type(e).__name__}: {e}"[:300]
            run.error_summary = "; ".join(x for x in (run.error_summary, msg) if x)
            session.commit()
            log.event("evaluate_failed", error=msg)
        tiers = dict(session.execute(
            select(Evaluation.cross_tier, func.count()).where(Evaluation.run_id == run_id)
            .group_by(Evaluation.cross_tier)).all())
        return AttachResult(run_id, filename, saved, res, tiers.get("strong_buy", 0), tiers.get("buy", 0),
                            msgs.split("; ") if msgs else [])
    finally:
        lock.__exit__(None, None, None)


def walmart_sources(session: Session, run: Run, days: int = 7) -> list[tuple[Run, int]]:
    """Other finished runs within `days` of this one that have Walmart prices, with how many: the
    runs whose Walmart prices can be copied into it. Newest first."""
    lo, hi = run.started_at - timedelta(days=days), run.started_at + timedelta(days=days)
    rows = session.execute(
        select(Run, func.count(Observation.id)).join(Observation, Observation.run_id == Run.id)
        .where(Observation.store == "walmart", Run.id != run.id, Run.status.in_(FINISHED),
               Run.started_at >= lo, Run.started_at <= hi)
        .group_by(Run.id).order_by(Run.started_at.desc(), Run.id.desc())).all()
    return [(r, n) for r, n in rows]


def _check_target(session: Session, run_id: int) -> Run:
    run = session.get(Run, run_id)
    if run is None:
        raise AttachError(f"no run with id {run_id}")
    session.refresh(run)
    if run.status not in FINISHED:
        raise AttachError(f"run {run_id} is {run.status}; Walmart prices can be added once it has finished")
    read_stores = stores_read(session, run_id)
    if "walmart" in read_stores:
        raise AttachError(f"run {run_id} already has Walmart prices")
    if "amazon" not in read_stores:
        raise AttachError(f"run {run_id} did not read Amazon")
    return run


def copy_walmart(session: Session, settings: Settings, run_id: int, from_run_id: int,
                 data_dir: Path) -> AttachResult:
    """Copy another run's Walmart prices into a run that read Amazon but not Walmart, and
    re-evaluate it. Nothing is read again. The copies keep the time they were read.

    Raises AttachError (nothing changed) when either run does not fit."""
    from arbiter.items import tracked_options

    data_dir = Path(data_dir)
    try:
        lock = RunLock(data_dir / "attach.lock", what="Walmart export")
        lock.__enter__()
    except AlreadyRunning:
        raise AttachError("Walmart prices are being added right now; try again in a moment")
    try:
        run = _check_target(session, run_id)
        if from_run_id == run_id:
            raise AttachError("choose a different run to copy Walmart prices from")
        source = session.get(Run, from_run_id)
        if source is None:
            raise AttachError(f"no run with id {from_run_id}")
        if source.status not in FINISHED:
            raise AttachError(f"run {from_run_id} is {source.status}")
        wanted = {o.id for o in tracked_options(session, _run_items(data_dir, run_id), store="walmart")}
        src = list(session.scalars(select(Observation).where(
            Observation.run_id == from_run_id, Observation.store == "walmart").order_by(Observation.id)))
        if not src:
            raise AttachError(f"run {from_run_id} has no Walmart prices")
        copied = [o for o in src if o.option_id in wanted]
        if not copied:
            raise AttachError(f"run {from_run_id} has no Walmart prices for the items in run {run_id}")
        cols = [c.key for c in Observation.__table__.columns if c.key not in ("id", "run_id")]
        for o in copied:
            session.add(Observation(run_id=run_id, **{c: getattr(o, c) for c in cols}))

        res = StoreResult("walmart", read=sum(o.available for o in copied),
                          unavailable=sum(not o.available for o in copied))
        log = RunLog(log_path(data_dir, run_id))
        log.event(COPIED, from_run=from_run_id, copied=len(copied), skipped=len(src) - len(copied))
        session.commit()
        try:
            evaluate_run(session, run_id, settings)
            log.event("run_evaluated", run_id=run_id)
        except Exception as e:  # keep the Walmart prices even if evaluation fails
            session.rollback()
            msg = f"evaluation failed: {type(e).__name__}: {e}"[:300]
            run.error_summary = "; ".join(x for x in (run.error_summary, msg) if x)
            session.commit()
            log.event("evaluate_failed", error=msg)
        tiers = dict(session.execute(
            select(Evaluation.cross_tier, func.count()).where(Evaluation.run_id == run_id)
            .group_by(Evaluation.cross_tier)).all())
        return AttachResult(run_id, f"run {from_run_id}", None, res, tiers.get("strong_buy", 0),
                            tiers.get("buy", 0))
    finally:
        lock.__exit__(None, None, None)


def export_events(data_dir: Path, run_id: int) -> list[dict]:
    """The run log's Walmart export events (attached, copied, ignored, failed), oldest first."""
    from arbiter.review import read_log

    return [r for r in read_log(log_path(data_dir, run_id))
            if r.get("event") in (ATTACHED, COPIED, IGNORED, FAILED)]
