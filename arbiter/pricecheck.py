"""The price-check job: read every tracked option (store listing) and save observations.

One store at a time, one tab, listings in random order; each listing is read once per run.
One bad page never stops a run.
"""
from __future__ import annotations

import json
import random
import re
import time
from contextlib import nullcontext
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Callable, Iterable, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from arbiter.cleanup import clean_debug
from arbiter.browser.pacing import PageCapReached, Pacer
from arbiter.config import DATA_DIR, Settings
from arbiter.db.models import Observation, Option, Run, utcnow
from arbiter.evaluate import evaluate_run
from arbiter.pricing.units import UnitError, parse_size_text
from arbiter.runlog import RunLog
from arbiter.stores.base import Blocked, Offer, SignedOut
from arbiter.stores.walmart_list import ListRead

# Walmart first: its bot check is the strictest, so it gets the freshest browser session.
STORES = ("walmart", "amazon")
RUN_TIMEOUT_SEC = 60 * 60
DRIFT_THRESHOLD = 0.30
SIZE_TOLERANCE = Decimal("0.01")


class NoPacer:
    """For a list read from a file: no page loads, so no delays and no page cap."""

    pages = 0

    def before_page(self) -> float:
        return 0.0


class Adapter(Protocol):
    store: str
    page: object

    def get_offer(self, option: Option) -> Offer: ...


@dataclass
class StoreResult:
    store: str
    status: str = "ok"  # ok | blocked | signed_out | page_cap | timed_out
    message: str | None = None
    read: int = 0
    unavailable: int = 0
    failed: int = 0
    skipped: int = 0
    pages: int = 0
    location: str | None = None
    warnings: list[str] = field(default_factory=list)


@dataclass
class RunResult:
    run_id: int
    status: str
    stores: list[StoreResult]
    error_summary: str | None


def delivery_zip(text: str | None) -> str | None:
    """Only the ZIP code of the delivery address is kept; the street address is never logged."""
    zips = re.findall(r"(?<!\d)(\d{5})(?!\d)", text or "")
    return zips[-1] if zips else None


def size_warnings(option: Option, raw: str | None) -> list[str]:
    """Compare the size shown on the page with the option's catalog size."""
    if not raw:
        return ["size not shown on page"]
    try:
        page_size = parse_size_text(raw)
    except UnitError:
        return [f"size not understood: {raw[:60]!r}"]
    cat_value, unit = option.size, option.product.size_unit
    if page_size.unit != unit:
        return [f"page unit {page_size.unit} differs from catalog unit {unit}"]
    if abs(page_size.value - cat_value) > cat_value * SIZE_TOLERANCE:
        return [f"page size {page_size.value} {page_size.unit} differs from catalog {cat_value}"]
    return []


def _observation(run_id: int, option: Option, offer: Offer | None, warnings: list[str]) -> Observation:
    o = offer
    return Observation(
        run_id=run_id,
        option_id=option.id,
        store=option.store,
        available=bool(o and o.available),
        list_price=o.list_price if o else None,
        sns_price=o.sns_price if o else None,
        coupon_type=o.coupon_type if o else None,
        coupon_value=o.coupon_value if o else None,
        coupon_applies_to_sns=o.coupon_applies_to_sns if o else None,
        coupon_applies_to_cart=o.coupon_applies_to_cart if o else None,
        walmart_cash=o.walmart_cash if o else None,
        sold_by=o.sold_by if o else None,
        raw_size_text=o.raw_size_text if o else None,
        scraped_at=utcnow(),
        parse_warnings=json.dumps(warnings) if warnings else None,
    )


class DebugSaver:
    """Saves a screenshot and the page HTML to data/debug/<run-id>/."""

    def __init__(self, root: Path | None, save_all: bool = False):
        self.root = root
        self.save_all = save_all

    def save(self, page, name: str, screenshot: bool = True) -> None:
        if self.root is None or page is None:
            return
        try:
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / f"{name}.html").write_text(page.content(), encoding="utf-8")
            if screenshot:
                page.screenshot(path=str(self.root / f"{name}.png"), full_page=False)
        except Exception:
            pass  # debugging aids must never break a run


def check_store(
    session: Session,
    run_id: int,
    adapter: Adapter,
    options: list[Option],
    pacer: Pacer,
    log: RunLog,
    debug: DebugSaver,
    deadline: float,
    clock: Callable[[], float] = time.monotonic,
    location_reader: Callable[[object], str | None] | None = None,
) -> StoreResult:
    store = adapter.store
    res = StoreResult(store)
    attempted = 0

    def skip_rest(rest: Iterable[Option], reason: str) -> None:
        for o in rest:
            session.add(_observation(run_id, o, None, [reason]))
            res.skipped += 1

    for idx, opt in enumerate(options):
        if clock() > deadline:
            res.status, res.message = "timed_out", "run exceeded 60 minutes"
            skip_rest(options[idx:], "skipped: run timed out")
            break
        tries = 0
        stop = False
        while True:
            try:
                pacer.before_page()
            except PageCapReached as e:
                res.status, res.message = "page_cap", str(e)
                skip_rest(options[idx:], "skipped: page cap reached")
                stop = True
                break
            try:
                offer = adapter.get_offer(opt)
            except Blocked as e:
                debug.save(adapter.page, f"{store}-option{opt.id}-blocked")
                res.status, res.message = "blocked", str(e)
                log.event("store_blocked", store=store, item_id=opt.product_id, option_id=opt.id, reason=str(e))
                skip_rest(options[idx:], "blocked")
                stop = True
                break
            except SignedOut as e:
                debug.save(adapter.page, f"{store}-option{opt.id}-signed-out")
                res.status, res.message = "signed_out", str(e)
                log.event("store_signed_out", store=store, item_id=opt.product_id, option_id=opt.id, reason=str(e))
                skip_rest(options[idx:], "signed out")
                stop = True
                break
            except Exception as e:  # parse failures, timeouts, anything per-item
                tries += 1
                debug.save(adapter.page, f"{store}-option{opt.id}-try{tries}")
                log.event("item_failed", store=store, item_id=opt.product_id, option_id=opt.id, attempt=tries,
                          error=f"{type(e).__name__}: {e}"[:300])
                if tries < 2:
                    continue
                attempted += 1
                res.failed += 1
                session.add(_observation(run_id, opt, None, [f"parse failed: {type(e).__name__}: {e}"[:300]]))
                break
            else:
                attempted += 1
                if debug.save_all:
                    debug.save(adapter.page, f"pages/{store}-option{opt.id}", screenshot=False)
                if res.location is None and location_reader is not None:
                    try:
                        res.location = delivery_zip(location_reader(adapter.page))
                        log.event("store_location", store=store, zip=res.location)
                    except Exception:
                        pass
                warnings = list(offer.warnings)
                if offer.available:
                    warnings += size_warnings(opt, offer.raw_size_text)
                    res.read += 1
                else:
                    res.unavailable += 1
                session.add(_observation(run_id, opt, offer, warnings))
                log.event("item_read", store=store, item_id=opt.product_id, option_id=opt.id, available=offer.available,
                          list_price=offer.list_price, sns_price=offer.sns_price,
                          coupon=[offer.coupon_type, offer.coupon_value], walmart_cash=offer.walmart_cash,
                          size=offer.raw_size_text, warnings=warnings)
                break
        session.commit()
        if stop:
            break

    res.pages = pacer.pages
    if attempted >= 3 and res.failed / attempted > DRIFT_THRESHOLD:
        res.warnings.append(f"{store.title()} layout may have changed: {res.failed} of {attempted} items failed to parse")
    session.commit()
    return res


LIST_NAMES = {"walmart": "the Walmart list: add it to the list on walmart.com",
              "amazon": "the Amazon list: add it to the Arbiter list on amazon.com"}
SNS_NOTE = "S&S estimated"  # starts the note on an S&S price carried from an earlier product-page read


def carry_sns(session: Session, run_id: int, days: int, now=None) -> int:
    """Amazon list exports have no Subscribe & Save price. For each available Amazon listing in the
    run without one, take the S&S discount (a share of the list price) from the listing's latest
    product-page read within `days` and apply it to today's list price. Returns how many were set."""
    from datetime import timedelta

    now = now or utcnow()
    n = 0
    rows = session.scalars(select(Observation).where(
        Observation.run_id == run_id, Observation.store == "amazon", Observation.available.is_(True),
        Observation.sns_price.is_(None), Observation.list_price.is_not(None)))
    for obs in rows:
        src = session.scalars(select(Observation).where(
            Observation.option_id == obs.option_id, Observation.run_id != run_id,
            Observation.sns_price.is_not(None), Observation.list_price.is_not(None),
            Observation.scraped_at >= now - timedelta(days=days),
            (Observation.parse_warnings.is_(None)) | (Observation.parse_warnings.not_like(f'%"{SNS_NOTE}%')))
            .order_by(Observation.scraped_at.desc(), Observation.id.desc()).limit(1)).first()
        if src is None or not src.list_price or src.sns_price >= src.list_price:
            continue
        rate = 1 - src.sns_price / src.list_price
        obs.sns_price = (obs.list_price * (1 - rate)).quantize(Decimal("0.01"))
        warnings = json.loads(obs.parse_warnings) if obs.parse_warnings else []
        warnings.append(f"{SNS_NOTE}: {rate * 100:.0f}% off, as on the {src.scraped_at:%Y-%m-%d} product page")
        obs.parse_warnings = json.dumps(warnings)
        n += 1
    return n


def check_store_list(
    session: Session,
    run_id: int,
    adapter,
    options: list[Option],
    pacer: Pacer,
    log: RunLog,
    debug: DebugSaver,
    sns_carry_days: int | None = None,
) -> StoreResult:
    """Read every option from one list (the Walmart list page, or a list file the user exported).
    One retry on a parse failure. With `sns_carry_days`, Amazon S&S prices come from `carry_sns`."""
    store = adapter.store
    res = StoreResult(store)

    def mark_all(reason: str) -> None:
        for o in options:
            session.add(_observation(run_id, o, None, [reason]))
        res.skipped = len(options)

    read = None
    for attempt in (1, 2):
        try:
            pacer.before_page()
        except PageCapReached as e:
            res.status, res.message = "page_cap", str(e)
            mark_all("skipped: page cap reached")
            break
        try:
            read = adapter.read_list()
            break
        except Blocked as e:
            debug.save(adapter.page, f"{store}-list-blocked")
            res.status, res.message = "blocked", str(e)
            log.event("store_blocked", store=store, reason=str(e))
            mark_all("blocked")
            break
        except SignedOut as e:
            debug.save(adapter.page, f"{store}-list-signed-out")
            res.status, res.message = "signed_out", str(e)
            log.event("store_signed_out", store=store, reason=str(e))
            mark_all("signed out")
            break
        except Exception as e:
            debug.save(adapter.page, f"{store}-list-try{attempt}")
            log.event("list_failed", store=store, attempt=attempt, error=f"{type(e).__name__}: {e}"[:300])
            if attempt == 2:
                res.failed = len(options)
                res.warnings.append(f"{store.title()} list page could not be read: {type(e).__name__}: {e}"[:200])
                for o in options:
                    session.add(_observation(run_id, o, None, [f"parse failed: {type(e).__name__}: {e}"[:300]]))

    if read is not None:
        if debug.save_all:
            debug.save(adapter.page, f"pages/{store}-list", screenshot=False)
        res.warnings += read.warnings
        missing = 0
        for o in options:
            offer = read.offers.get(o.listing_id)
            if offer is None:
                missing += 1
                res.failed += 1
                session.add(_observation(run_id, o, None, [f"not on {LIST_NAMES[store]}"]))
                continue
            warnings = list(offer.warnings)
            if offer.available:
                if store == "walmart":
                    warnings += size_warnings(o, offer.raw_size_text)
                elif offer.raw_size_text:
                    # Amazon list sizes are loose labels ("Bite", "0.5 PT" for 6 oz): flag only a
                    # size in the catalog's unit that differs.
                    warnings += [w for w in size_warnings(o, offer.raw_size_text) if w.startswith("page size")]
                res.read += 1
            else:
                res.unavailable += 1
            session.add(_observation(run_id, o, offer, warnings))
            log.event("item_read", store=store, item_id=o.product_id, option_id=o.id, available=offer.available,
                      list_price=offer.list_price, walmart_cash=offer.walmart_cash,
                      coupon=[offer.coupon_type, offer.coupon_value], size=offer.raw_size_text, warnings=warnings)
        if missing:
            res.warnings.append(f"{missing} tracked {store.title()} listing(s) are not on the {store.title()} list")
        if store == "amazon" and sns_carry_days:
            session.flush()
            carried = carry_sns(session, run_id, sns_carry_days)
            if carried:
                log.event("sns_carried", store=store, count=carried, days=sns_carry_days)
        tracked = {o.listing_id for o in options}
        extra = sorted(set(read.offers) - tracked)
        if extra:
            log.event("list_extra_items", store=store, listing_ids=extra)
    res.pages = pacer.pages
    session.commit()
    return res


STATUS_MESSAGES = {
    "blocked": "{Store} blocked by a bot check (not solved automatically); re-run {store} later with `arbiter run --store {store}`",
    "signed_out": "{Store} is signed out; run `arbiter login`",
    "page_cap": "{Store} hit the page cap; some items were skipped",
    "timed_out": "{Store} stopped: run exceeded 60 minutes",
}


def summarize(results: list[StoreResult]) -> tuple[str, str | None]:
    msgs: list[str] = []
    for r in results:
        if r.status != "ok":
            msgs.append(STATUS_MESSAGES[r.status].format(Store=r.store.title(), store=r.store))
        msgs += r.warnings
        if r.failed:
            msgs.append(f"{r.store.title()}: {r.failed} item(s) failed to parse")
    if any(r.status == "timed_out" for r in results):
        status = "timed_out"
    elif any(r.status != "ok" for r in results):
        status = "partial"
    else:
        status = "completed"
    return status, "; ".join(msgs) or None


def select_options(session: Session, item_ids: list[int] | None) -> list[Option]:
    """Active options of active items, or of the given items (product ids)."""
    from arbiter.items import tracked_options

    return tracked_options(session, item_ids)


def run_price_check(
    session: Session,
    settings: Settings,
    selectors: dict,
    *,
    stores: Iterable[str] = STORES,
    item_ids: list[int] | None = None,
    trigger: str = "manual",
    headless: bool | None = None,
    save_html: bool = False,
    data_dir: Path = DATA_DIR,
    echo=None,
    walmart_list: ListRead | None = None,
    walmart_source: str | None = None,
    amazon_list: ListRead | None = None,
    amazon_source: str | None = None,
) -> RunResult:
    """Open the browser profile and check each store in turn. Caller holds the RunLock.

    With `walmart_list` / `amazon_list` (read from a file the user exported), that store's prices
    come from it and the browser opens only for the other store (not at all when every store in
    the run has a file)."""
    from arbiter.browser.profile import open_profile
    from arbiter.stores.amazon import AmazonAdapter
    from arbiter.stores.common import location_text
    from arbiter.stores.walmart import WalmartAdapter
    from arbiter.stores.walmart_file import FileListAdapter
    files = {"walmart": (walmart_list, walmart_source), "amazon": (amazon_list, amazon_source)}
    from arbiter.stores.walmart_list import WalmartListAdapter

    options = select_options(session, item_ids)
    by_store = {s: [o for o in options if o.store == s] for s in STORES}
    run = Run(trigger=trigger, status="running")
    session.add(run)
    session.commit()
    log = RunLog(data_dir / "logs" / f"run-{run.id}.jsonl", echo=echo)
    debug = DebugSaver(data_dir / "debug" / str(run.id), save_all=save_html)
    log.event("run_started", run_id=run.id, trigger=trigger, items=sorted({o.product_id for o in options}),
              options={s: len(by_store[s]) for s in stores}, stores=list(stores))
    cleaned = clean_debug(data_dir)  # debug files are kept 14 days
    if cleaned.removed or cleaned.failed:
        log.event("debug_cleaned", removed=[f.name for f in cleaned.removed], freed_bytes=cleaned.freed_bytes,
                  failed=cleaned.failed)
    deadline = time.monotonic() + RUN_TIMEOUT_SEC
    rng = random.Random()
    results: list[StoreResult] = []
    adapters = {"amazon": AmazonAdapter, "walmart": WalmartAdapter}

    browser_stores = list(stores)
    try:
        for store in list(browser_stores):
            read, source = files[store]
            if read is None:
                continue
            # Prices from the list file the user exported: no browser for this store.
            browser_stores.remove(store)
            log.event("store_started", store=store, mode="file", file=source, total=len(by_store[store]))
            r = check_store_list(session, run.id, FileListAdapter(read, store), by_store[store], NoPacer(), log, debug,
                                 sns_carry_days=settings.amazon.sns_carry_days)
            log.event("store_finished", store=store, status=r.status, read=r.read, unavailable=r.unavailable,
                      failed=r.failed, skipped=r.skipped, pages=0)
            results.append(r)
        with (open_profile(settings.browser, headless=headless) if browser_stores else nullcontext()) as ctx:
            page = (ctx.pages[0] if ctx.pages else ctx.new_page()) if ctx is not None else None
            for store in browser_stores:
                sel = selectors[store]
                order = by_store[store][:]
                rng.shuffle(order)
                if store == "walmart" and settings.walmart.list_url:
                    log.event("store_started", store=store, mode="list", total=len(order))
                    r = check_store_list(
                        session, run.id, WalmartListAdapter(page, sel, settings.walmart.list_url, rng),
                        by_store[store], Pacer(settings.browser, rng), log, debug,
                    )
                    if r.status == "ok":
                        r.location = delivery_zip(location_text(page, sel))
                        log.event("store_location", store=store, zip=r.location)
                else:
                    log.event("store_started", store=store, order=[o.id for o in order], total=len(order))
                    r = check_store(
                        session, run.id, adapters[store](page, sel, rng), order,
                        Pacer(settings.browser, rng), log, debug, deadline,
                        location_reader=lambda p, s=sel: location_text(p, s),
                    )
                log.event("store_finished", store=store, status=r.status, read=r.read,
                          unavailable=r.unavailable, failed=r.failed, skipped=r.skipped, pages=r.pages)
                results.append(r)
                if r.status == "timed_out":
                    break
        run.status, run.error_summary = summarize(results)
        session.commit()
        try:
            evaluate_run(session, run.id, settings)
            log.event("run_evaluated", run_id=run.id)
        except Exception as e:  # a bad evaluation must not lose the observations
            session.rollback()
            msg = f"evaluation failed: {type(e).__name__}: {e}"[:300]
            run.error_summary = "; ".join(x for x in (run.error_summary, msg) if x)
            log.event("evaluate_failed", error=msg)
    except Exception as e:
        session.rollback()
        run.status = "failed"
        run.error_summary = f"{type(e).__name__}: {e}"[:500]
        log.event("run_failed", error=run.error_summary)
        raise
    finally:
        run.finished_at = utcnow()
        session.add(run)
        session.commit()
        log.event("run_finished", run_id=run.id, status=run.status, error_summary=run.error_summary)
    return RunResult(run.id, run.status, results, run.error_summary)


BLOCKED_NOTE = json.dumps(["blocked"])  # parse_warnings of a listing a bot check kept from being read


def blocked_count(session: Session, run_id: int, store: str) -> int:
    return len(session.scalars(select(Observation.id).where(
        Observation.run_id == run_id, Observation.store == store, Observation.parse_warnings == BLOCKED_NOTE)).all())


def retry_blocked(
    session: Session,
    settings: Settings,
    selectors: dict,
    run_id: int,
    store: str = "amazon",
    *,
    headless: bool | None = None,
    data_dir: Path = DATA_DIR,
    echo=None,
    time_left_sec: float = RUN_TIMEOUT_SEC,
    open_browser=None,
    adapter_factory=None,
) -> StoreResult | None:
    """The scheduled run's one retry: read again, in the same run, the listings a bot check stopped.

    Caller holds the RunLock. Returns None when nothing was blocked. The run is marked running
    while the retry reads, then its status and summary are worked out again and it is re-evaluated."""
    from sqlalchemy import delete

    if open_browser is None:
        from arbiter.browser.profile import open_profile as open_browser
    if adapter_factory is None:
        from arbiter.stores.amazon import AmazonAdapter
        from arbiter.stores.walmart import WalmartAdapter
        adapter_factory = {"amazon": AmazonAdapter, "walmart": WalmartAdapter}[store]
    from arbiter.stores.common import location_text

    run = session.get(Run, run_id)
    old = list(session.scalars(select(Observation).where(
        Observation.run_id == run_id, Observation.store == store, Observation.parse_warnings == BLOCKED_NOTE)))
    if run is None or not old:
        return None
    old_ids = {o.option_id: o.id for o in old}
    rng = random.Random()
    options = [session.get(Option, o.option_id) for o in old]
    rng.shuffle(options)
    log = RunLog(data_dir / "logs" / f"run-{run_id}.jsonl", echo=echo)
    prev_status, prev_summary = run.status, run.error_summary
    run.status = "running"
    session.commit()
    log.event("store_retry", store=store, total=len(options))
    log.event("store_started", store=store, order=[o.id for o in options], total=len(options), retry=True)
    res: StoreResult | None = None
    try:
        with open_browser(settings.browser, headless=headless) as ctx:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            sel = selectors[store]
            res = check_store(
                session, run_id, adapter_factory(page, sel, rng), options, Pacer(settings.browser, rng), log,
                DebugSaver(data_dir / "debug" / str(run_id)), time.monotonic() + time_left_sec,
                location_reader=lambda p, s=sel: location_text(p, s),
            )
        log.event("store_finished", store=store, status=res.status, read=res.read, unavailable=res.unavailable,
                  failed=res.failed, skipped=res.skipped, pages=res.pages, retry=True)
    finally:
        session.rollback()
        # Drop the old "blocked" rows of the listings that now have a newer observation.
        newer = set(session.scalars(select(Observation.option_id).where(
            Observation.run_id == run_id, Observation.store == store, Observation.id.not_in(list(old_ids.values())))))
        for option_id, obs_id in old_ids.items():
            if option_id in newer:
                session.execute(delete(Observation).where(Observation.id == obs_id))
        run = session.get(Run, run_id)
        if res is None:
            run.status = prev_status
            run.error_summary = "; ".join(x for x in (prev_summary, f"{store.title()} retry failed") if x)
        else:
            was_blocked = STATUS_MESSAGES["blocked"].format(Store=store.title(), store=store)
            # The blocked message itself contains "; ", so take it out whole before splitting.
            kept = [m for m in (prev_summary or "").replace(was_blocked, "").split("; ") if m.strip()]
            run.status, msgs = summarize([res])
            run.error_summary = "; ".join(kept + ([msgs] if msgs else [])) or None
        run.finished_at = utcnow()
        session.commit()
        try:
            evaluate_run(session, run_id, settings)
            log.event("run_evaluated", run_id=run_id)
        except Exception as e:
            session.rollback()
            log.event("evaluate_failed", error=f"{type(e).__name__}: {e}"[:300])
        log.event("run_finished", run_id=run_id, status=run.status, error_summary=run.error_summary, retry=True)
    return res
