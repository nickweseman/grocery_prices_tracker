"""Store list exports: add the user's Walmart or Amazon List export to a run that has the other
store's prices (Phase 5), or start the day's run from the first export.

The user exports each list with a bookmarklet in their own browser. Since 2026-12-12 the 6:00 AM
automated Amazon read is paused (Amazon's bot check), so the day's first export (either store)
starts a run with that store only, and the other store's export is added to it: no browser, no
store read again. Same parsing and rules as "Upload Walmart List and Run". Only the first export
of a store for a run is used.

Later exports (approved 2026-12-12): once today has a run with a store's prices, a new export of
that store starts a new run, and the other store's prices are copied into it from today's latest
run that has them, so every run after the first pair is complete at once. Prices are only copied
from today's runs; earlier runs are never changed.
"""
from __future__ import annotations

import json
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
from arbiter.stores.amazon_file import parse_amazon_list_file
from arbiter.stores.base import ParseError
from arbiter.stores.walmart_file import FileListAdapter, parse_walmart_list_file

ATTACHED = "walmart_attached"
COPIED = "walmart_copied"
IGNORED = "walmart_export_ignored"
FAILED = "walmart_export_failed"
EXPORT_STORES = ("walmart", "amazon")
PARSERS = {"walmart": parse_walmart_list_file, "amazon": parse_amazon_list_file}
FILE_PREFIX = {"walmart": "Walmart-List-", "amazon": "Amazon-List-"}


def attached_event(store: str) -> str:
    return f"{store}_attached"


def copied_event(store: str) -> str:
    return f"{store}_copied"


def ignored_event(store: str) -> str:
    return f"{store}_export_ignored"


def failed_event(store: str) -> str:
    return f"{store}_export_failed"


def export_store(filename: str | None, text: str | None = None) -> str | None:
    """Which store an export is from: by the bookmarklet's file name, else by the header line."""
    name = Path(filename or "").name
    for store, prefix in FILE_PREFIX.items():
        if name.lower().startswith(prefix.lower()):
            return store
    first = (text or "").lstrip("\ufeff").split("\n", 1)[0].lower()
    cols = {c.strip() for c in first.replace(",", "\t").split("\t")}
    if "asin" in cols:
        return "amazon"
    if cols & {"walmart id", "item id"}:
        return "walmart"
    return None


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
    copied_from: int | None = None  # the run the other store's prices were copied from


def log_path(data_dir: Path, run_id: int) -> Path:
    return Path(data_dir) / "logs" / f"run-{run_id}.jsonl"


def stores_read(session: Session, run_id: int) -> set[str]:
    return set(session.scalars(select(Observation.store).where(Observation.run_id == run_id).distinct()))


STOPPED_NOTES = (json.dumps(["blocked"]), json.dumps(["signed out"]))


def stores_priced(session: Session, run_id: int) -> set[str]:
    """The stores the run has prices for: read, and not stopped by a bot check or a sign-in page.
    A run whose Amazon read was blocked (2026-12-12, run 16) does not have Amazon prices, so the
    day's Amazon export starts a run of its own instead of being turned away."""
    stopped = set(session.scalars(select(Observation.store).where(
        Observation.run_id == run_id, Observation.parse_warnings.in_(STOPPED_NOTES)).distinct()))
    return stores_read(session, run_id) - stopped


def waiting_for(session: Session, run: Run) -> str | None:
    """The store a finished one-store run still lacks (it read the other one), else None."""
    if run.status not in FINISHED:
        return None
    read = stores_priced(session, run.id)
    if len(read) != 1 or stores_read(session, run.id) != read:
        return None
    return next(iter(set(EXPORT_STORES) - read), None)


def is_waiting(session: Session, run: Run, store: str = "walmart") -> bool:
    """A finished run that read the other store but not `store` (default: Amazon but not Walmart)."""
    return waiting_for(session, run) == store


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


def waiting_run(session: Session, day: date | None = None, store: str = "walmart") -> Run | None:
    """The latest run started today (local date) that is waiting for `store`."""
    return next((r for r in runs_started_on(session, day) if is_waiting(session, r, store)), None)


def _run_items(data_dir: Path, run_id: int) -> list[int] | None:
    """The items (product ids) the run covered, from its log."""
    from arbiter.review import read_log

    for rec in read_log(log_path(data_dir, run_id)):
        if rec.get("event") == "run_started" and rec.get("items"):
            return [int(i) for i in rec["items"]]
    return None


def _lock(data_dir: Path) -> RunLock:
    try:
        lock = RunLock(data_dir / "attach.lock", what="store export")
        lock.__enter__()
    except AlreadyRunning:
        raise AttachError("another export is being added right now; try again in a moment")
    return lock


def _parse(store: str, text: str, filename: str, session: Session | None = None):
    try:
        read = PARSERS[store](text, filename)
    except ParseError as e:
        raise AttachError(f"{store.title()} list file {filename}: {e}")
    if store == "amazon" and session is not None:
        from arbiter.slots import record_export

        record_export(session, read)  # what the export shows about same-day slots
    return read


def _save_upload(data_dir: Path, text: str, filename: str) -> Path:
    saved = data_dir / "uploads" / f"{datetime.now():%Y%m%dT%H%M%S}_{re.sub(r'[^A-Za-z0-9._-]', '_', filename)}"
    saved.parent.mkdir(parents=True, exist_ok=True)
    saved.write_text(text, encoding="utf-8")
    return saved


def attach_walmart(session: Session, settings: Settings, run_id: int, text: str, filename: str,
                   data_dir: Path) -> AttachResult:
    """Add an export's Walmart prices to a run that read Amazon only, and re-evaluate it."""
    return attach_export(session, settings, run_id, "walmart", text, filename, data_dir)


def attach_export(session: Session, settings: Settings, run_id: int, store: str, text: str, filename: str,
                  data_dir: Path, record_slots: bool = True) -> AttachResult:
    """Add an export's prices for `store` to a run that read only the other store, and re-evaluate it.

    Raises AttachError (nothing changed) when the run cannot take it or the file is not an export."""
    from arbiter.items import tracked_options

    data_dir = Path(data_dir)
    other = next(s for s in EXPORT_STORES if s != store)
    lock = _lock(data_dir)
    try:
        run = session.get(Run, run_id)
        if run is None:
            raise AttachError(f"no run with id {run_id}")
        session.refresh(run)
        if run.status not in FINISHED:
            raise AttachError(f"run {run_id} is {run.status}; a {store.title()} export can be added once it has finished")
        read_stores = stores_read(session, run_id)
        if store in read_stores:
            raise AttachError(f"run {run_id} already has {store.title()} prices (only the first export for a run is used)"
                              + ("; \"Upload Walmart List and Run\" starts a fresh run with this file"
                                 if store == "walmart" else ""))
        if other not in read_stores:
            raise AttachError(f"run {run_id} did not read {other.title()}")
        read = _parse(store, text, filename, session if record_slots else None)
        saved = _save_upload(data_dir, text, filename)

        log = RunLog(log_path(data_dir, run_id))
        options = tracked_options(session, _run_items(data_dir, run_id), store=store)
        log.event(attached_event(store), file=filename, saved=saved.name, total=len(options))
        log.event("store_started", store=store, mode="file", file=filename, total=len(options))
        res = check_store_list(session, run_id, FileListAdapter(read, store), options, NoPacer(), log,
                               DebugSaver(None), sns_carry_days=settings.amazon.sns_carry_days)
        log.event("store_finished", store=store, status=res.status, read=res.read, unavailable=res.unavailable,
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


def latest_priced_run(session: Session, store: str, exclude: int | None = None, day: date | None = None) -> Run | None:
    """Today's (local date) latest finished run with prices for `store`."""
    return next((r for r in runs_started_on(session, day)
                 if r.id != exclude and r.status in FINISHED and store in stores_priced(session, r.id)), None)


def start_export_run(session: Session, settings: Settings, store: str, text: str, filename: str,
                     data_dir: Path, copy_other: bool = True, record_slots: bool = True) -> AttachResult:
    """Start a run from one store's export (no browser). The other store's prices are copied from
    today's latest run that has them; with none, the run waits for the other store's export.
    Raises AttachError (no run made) when the file is not an export."""
    from arbiter.pricecheck import run_price_check

    data_dir = Path(data_dir)
    lock = _lock(data_dir)
    try:
        read = _parse(store, text, filename, session if record_slots else None)
        saved = _save_upload(data_dir, text, filename)
        kw = {f"{store}_list": read, f"{store}_source": filename}
        result = run_price_check(session, settings, {}, stores=(store,), trigger="export", data_dir=data_dir, **kw)
        RunLog(log_path(data_dir, result.run_id)).event(attached_event(store), file=filename, saved=saved.name,
                                                        started_run=True)
        res = result.stores[0]
        other = next(s for s in EXPORT_STORES if s != store)
        source = latest_priced_run(session, other, exclude=result.run_id) if copy_other else None
        if source is not None:
            _copy_prices(session, settings, result.run_id, source.id, other, data_dir)
        tiers = dict(session.execute(
            select(Evaluation.cross_tier, func.count()).where(Evaluation.run_id == result.run_id)
            .group_by(Evaluation.cross_tier)).all())
        return AttachResult(result.run_id, filename, saved, res, tiers.get("strong_buy", 0), tiers.get("buy", 0),
                            result.error_summary.split("; ") if result.error_summary else [],
                            copied_from=source.id if source is not None else None)
    finally:
        lock.__exit__(None, None, None)


def add_export(session: Session, settings: Settings, text: str, filename: str, data_dir: Path,
               run_id: int | None = None) -> tuple[AttachResult, bool]:
    """Use a list export (either store), as the watcher does: add it to `run_id`, else to today's
    latest run waiting for that store, else start a run with it. Returns the result and whether a
    run was started. Raises AttachError (nothing changed) when it cannot be used."""
    store = export_store(filename, text)
    if store is None:
        raise AttachError("not a list export: the first line needs ASIN (Amazon) or Walmart ID (Walmart)")
    if run_id is None and (run := waiting_run(session, store=store)) is not None:
        run_id = run.id
    if run_id is None:
        return start_export_run(session, settings, store, text, filename, data_dir), True
    return attach_export(session, settings, run_id, store, text, filename, data_dir), False


def compare_files(session: Session, settings: Settings, amazon: tuple[str, str], walmart: tuple[str, str],
                  data_dir: Path) -> AttachResult:
    """A run comparing exactly these two exports, each (text, filename), chosen by the user: nothing
    is copied from other runs and no browser opens. Both files are checked before the run starts."""
    for store, (text, name) in (("amazon", amazon), ("walmart", walmart)):
        found = export_store(name, text)
        if found != store:
            raise AttachError(f"{name} is not {'an Amazon' if store == 'amazon' else 'a Walmart'} list export"
                              + (f" (it is a {found.title()} one)" if found else ""))
        try:
            PARSERS[store](text, name)
        except ParseError as e:
            raise AttachError(f"{store.title()} list file {name}: {e}")
    # A chosen file may be days old: it says nothing about the slots now, so it is not recorded.
    first = start_export_run(session, settings, "amazon", amazon[0], amazon[1], data_dir, copy_other=False,
                             record_slots=False)
    return attach_export(session, settings, first.run_id, "walmart", walmart[0], walmart[1], data_dir,
                         record_slots=False)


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
    lock = _lock(data_dir)
    try:
        _check_target(session, run_id)
        return _copy_prices(session, settings, run_id, from_run_id, "walmart", data_dir)
    finally:
        lock.__exit__(None, None, None)


def _copy_prices(session: Session, settings: Settings, run_id: int, from_run_id: int, store: str,
                 data_dir: Path) -> AttachResult:
    """Copy one store's prices from another run into `run_id` and re-evaluate it (caller checks the
    target and holds the lock). The copies keep the time they were read."""
    from arbiter.items import tracked_options

    run = session.get(Run, run_id)
    name = store.title()
    if from_run_id == run_id:
        raise AttachError(f"choose a different run to copy {name} prices from")
    source = session.get(Run, from_run_id)
    if source is None:
        raise AttachError(f"no run with id {from_run_id}")
    if source.status not in FINISHED:
        raise AttachError(f"run {from_run_id} is {source.status}")
    wanted = {o.id for o in tracked_options(session, _run_items(data_dir, run_id), store=store)}
    src = list(session.scalars(select(Observation).where(
        Observation.run_id == from_run_id, Observation.store == store).order_by(Observation.id)))
    if not src:
        raise AttachError(f"run {from_run_id} has no {name} prices")
    copied = [o for o in src if o.option_id in wanted]
    if not copied:
        raise AttachError(f"run {from_run_id} has no {name} prices for the items in run {run_id}")
    cols = [c.key for c in Observation.__table__.columns if c.key not in ("id", "run_id")]
    for o in copied:
        session.add(Observation(run_id=run_id, **{c: getattr(o, c) for c in cols}))

    res = StoreResult(store, read=sum(o.available for o in copied),
                      unavailable=sum(not o.available for o in copied))
    log = RunLog(log_path(data_dir, run_id))
    log.event(copied_event(store), from_run=from_run_id, from_started=source.started_at.isoformat(),
              copied=len(copied), skipped=len(src) - len(copied))
    session.commit()
    try:
        evaluate_run(session, run_id, settings)
        log.event("run_evaluated", run_id=run_id)
    except Exception as e:  # keep the copied prices even if evaluation fails
        session.rollback()
        msg = f"evaluation failed: {type(e).__name__}: {e}"[:300]
        run.error_summary = "; ".join(x for x in (run.error_summary, msg) if x)
        session.commit()
        log.event("evaluate_failed", error=msg)
    tiers = dict(session.execute(
        select(Evaluation.cross_tier, func.count()).where(Evaluation.run_id == run_id)
        .group_by(Evaluation.cross_tier)).all())
    return AttachResult(run_id, f"run {from_run_id}", None, res, tiers.get("strong_buy", 0),
                        tiers.get("buy", 0), copied_from=from_run_id)


EXPORT_EVENTS = {f(s) for s in EXPORT_STORES for f in (attached_event, copied_event, ignored_event, failed_event)}


def export_events(data_dir: Path, run_id: int) -> list[dict]:
    """The run log's export events (attached, copied, ignored, failed; either store), oldest first.
    Each has `store` and `kind` (attached, copied, ignored or failed) added."""
    from arbiter.review import read_log

    out = []
    for r in read_log(log_path(data_dir, run_id)):
        e = r.get("event")
        if e in EXPORT_EVENTS:
            store, _, rest = e.partition("_")
            kind = rest.replace("export_", "")
            out.append({**r, "store": store, "kind": kind})
    return out
