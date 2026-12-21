"""The local web app: Review, Items, Item detail and Runs pages (FastAPI + Jinja2 + HTMX)."""
from __future__ import annotations

import json
import re
from contextlib import asynccontextmanager
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Iterator
from urllib.parse import urlencode, urlparse

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, sessionmaker
from starlette.middleware.trustedhost import TrustedHostMiddleware

from arbiter import carts as cartstep
from arbiter.attach import (
    AttachError, attach_export, compare_files, copy_walmart, export_events, waiting_for,
    walmart_sources,
)
from arbiter import items as catalog
from arbiter.config import DATA_DIR, DEFAULT_CONFIG_PATH, DEFAULT_DB_PATH, Settings, load_settings
from arbiter.db import make_engine, upgrade
from arbiter.db.models import Evaluation, IgnoredWarning, Observation, Option, Product, Run
from arbiter import settings_file as sf
from arbiter.evaluate import evaluate_runs, thresholds, winner_unit_of
from arbiter.pricing.history import is_all_time_low
from arbiter.fetchitem import FetchResult
from arbiter.filler import apply_choices, plan_filler, subtotals
from arbiter.review import (
    CROSS_LABEL, HIST_LABEL, UNIT_LABEL, all_past_units, build_review, current_run, fmt_duration, ignored_keys, latest_run, local,
    product_url, read_log, run_progress, warnings_of,
)
from arbiter.savings import run_savings, run_totals, savings_history
from arbiter.exports import ExportWatcher, export_folder
from arbiter.web.charts import history_series, item_chart_data, sparkline_svg
from arbiter.web.jobs import Launcher

HERE = Path(__file__).resolve().parent
LOOPBACK = ("127.0.0.1", "localhost")
# Extra host names the app answers to (e.g. a Cloudflare Tunnel hostname behind Cloudflare Access),
# one per line. Kept in the git-ignored data folder so the name stays out of the repo.
ALLOWED_HOSTS_FILE = "allowed_hosts.txt"
# Actions that open Edge on this computer's desktop: refused unless the page was opened on this PC.
LOCAL_ONLY_PATHS = ("/runs/start", "/login")
# Machine-to-machine MCP / OAuth endpoints authenticated by bearer/OAuth/client credentials, not cookies.
MCP_API_PATHS = ("/mcp", "/oauth/token", "/oauth/register")
LOCAL_ONLY_TEXT = "Only from this PC: this action opens Edge on the computer running the app."
MAX_UPLOAD_BYTES = 2_000_000


def load_allowed_hosts(data_dir: Path | str) -> list[str]:
    """Host names from data/allowed_hosts.txt (blank lines and # comments skipped)."""
    path = Path(data_dir) / ALLOWED_HOSTS_FILE
    if not path.is_file():
        return []
    hosts = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.split("#", 1)[0].strip().lower()
        if line and line not in hosts:
            hosts.append(line)
    return hosts


def is_local(request: Request) -> bool:
    """True when the page was opened on this computer (Host 127.0.0.1/localhost), not through a
    tunnel hostname. Checks the Host header: a tunnel connects from 127.0.0.1 too."""
    host = urlparse("//" + request.headers.get("host", "")).hostname or ""
    return host in LOOPBACK
ITEM_FIELDS = ("name", "category", "size_unit", "suggest_larger_threshold", "suggest_smaller_threshold", "notes")


# ---- template filters -------------------------------------------------------------

def money(v) -> str:
    if v is None:
        return "–"
    d = Decimal(v)
    return f"−${-d:.2f}" if d < 0 else f"${d:.2f}"


def cents(v) -> str:
    return "–" if v is None else f"{Decimal(v):.2f}¢"


def pct(v, places: int = 1) -> str:
    return "–" if v is None else f"{Decimal(v) * 100:.{places}f}%"


def when(v) -> str:
    v = local(v)
    return "–" if v is None else v.strftime("%b %d, %Y %I:%M %p").replace(" 0", " ")


def num(v) -> str:
    return "" if v is None else f"{Decimal(v).normalize():f}"


def _validation_errors(e: ValidationError) -> list[str]:
    return [f"{'.'.join(map(str, err['loc'])) or 'item'}: {err['msg']}" for err in e.errors()]


def create_app(
    db_path: Path | str = DEFAULT_DB_PATH,
    config_path: Path | str = DEFAULT_CONFIG_PATH,
    data_dir: Path | str = DATA_DIR,
    launcher: Launcher | None = None,
    selectors: dict | None = None,
    allowed_hosts: list[str] | None = None,
    watch_exports: bool = False,
    mcp_token_hash: str | None = None,
    oauth_server=None,
) -> FastAPI:
    from arbiter.stores.base import load_selectors

    db_path, config_path, data_dir = Path(db_path), Path(config_path), Path(data_dir)
    upgrade(db_path)
    SessionLocal = sessionmaker(make_engine(db_path), expire_on_commit=False)
    launcher = launcher or Launcher(db_path, config_path, data_dir)
    sel = selectors or load_selectors()

    # Walmart export pickup (Phase 5): `arbiter serve` watches the downloads folder.
    watcher = ExportWatcher(SessionLocal, config_path, data_dir) if watch_exports else None

    @asynccontextmanager
    async def lifespan(_app):
        if watcher is not None:
            watcher.start()
        yield
        if watcher is not None:
            watcher.stop()

    app = FastAPI(title="Grocery Price Arbiter", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    # Only answer to this computer's own names (stops DNS-rebinding pages from reaching the app).
    if allowed_hosts is None:
        allowed_hosts = [*LOOPBACK, *load_allowed_hosts(data_dir)]
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)

    @app.middleware("http")
    async def same_origin_only(request: Request, call_next):
        """Refuse state-changing requests sent by other websites open in the browser."""
        if request.method not in ("GET", "HEAD", "OPTIONS") and request.url.path not in MCP_API_PATHS:
            if request.url.path in LOCAL_ONLY_PATHS and not is_local(request):
                return PlainTextResponse(LOCAL_ONLY_TEXT, status_code=403)
            origin = request.headers.get("origin")
            site = request.headers.get("sec-fetch-site")
            if origin and urlparse(origin).netloc != request.headers.get("host", ""):
                return PlainTextResponse("Cross-site request refused", status_code=403)
            if not origin and site not in (None, "same-origin", "none"):
                return PlainTextResponse("Cross-site request refused", status_code=403)
        return await call_next(request)

    templates = Jinja2Templates(directory=str(HERE / "templates"))
    # Load each template once, like the code: a server left running across an update then keeps
    # showing the old pages instead of mixing new templates with old code (which crashes).
    templates.env.auto_reload = False
    templates.env.filters.update(money=money, cents=cents, pct=pct, when=when, num=num)
    templates.env.globals.update(UNIT_LABEL=UNIT_LABEL, CROSS_LABEL=CROSS_LABEL, HIST_LABEL=HIST_LABEL)
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")

    # Browsers and bookmark bars also ask the site root for these, without reading the page.
    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        return FileResponse(HERE / "static" / "favicon.ico", media_type="image/x-icon",
                            headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/apple-touch-icon.png", include_in_schema=False)
    @app.get("/apple-touch-icon-precomposed.png", include_in_schema=False)
    def apple_touch_icon():
        return FileResponse(HERE / "static" / "apple-touch-icon.png", media_type="image/png",
                            headers={"Cache-Control": "public, max-age=86400"})

    def db() -> Iterator[Session]:
        with SessionLocal() as s:
            yield s

    def page(request: Request, name: str, status_code: int = 200, **ctx) -> HTMLResponse:
        ctx.setdefault("local", is_local(request))
        return templates.TemplateResponse(request, name, ctx, status_code=status_code)

    def get_item_or_404(s: Session, item_id: int) -> Product:
        item = s.get(Product, item_id)
        if item is None:
            raise HTTPException(404, f"No item {item_id}")
        return item

    # ---- Review -------------------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    def review(request: Request, run: int | None = None, s: Session = Depends(db)):
        settings = load_settings(config_path)
        r = s.get(Run, run) if run is not None else latest_run(s)
        if run is not None and r is None:
            raise HTTPException(404, f"No run {run}")
        rv = build_review(s, r, settings, sel) if r is not None else None
        sparks = {}
        if rv is not None:
            series = history_series(s, [row.item.id for row in rv.rows if row.winner], r)
            sparks = {row.item.id: sparkline_svg(series.get(row.item.id, []), UNIT_LABEL[row.item.size_unit])
                      for row in rv.rows if row.winner}
        return page(request, "review.html", review=rv, settings=settings, sparks=sparks,
                    amazon_list=settings.amazon.list_url, walmart_list=settings.walmart.list_url,
                    export_folder=(watcher.folder if watcher and watcher.folder else export_folder(settings)),
                    saved_to_date=savings_history(s, settings).total,
                    wait=walmart_wait(s, r, settings) if r is not None else None)

    def walmart_wait(s: Session, run: Run, settings) -> dict:
        """The waiting-for-an-export banner (either store) and the run's export notes."""
        notes: list[tuple[str, str]] = []
        for e in export_events(data_dir, run.id):
            store = e["store"].title()
            if e["kind"] == "attached":
                try:  # log times are UTC; `when` shows naive UTC in local time
                    at = when(datetime.fromisoformat(e["ts"]).replace(tzinfo=None))
                except (KeyError, ValueError):
                    at = "–"
                notes.append(("", f"{store} prices from your export {e.get('file')}, "
                                  + (f"which started this run {at}." if e.get("started_run") else f"added {at}.")))
            elif e["kind"] == "copied":
                try:
                    src = f", started {when(datetime.fromisoformat(e['from_started']))}"
                except (KeyError, ValueError, TypeError):
                    src = ""
                notes.append(("", f"{store} prices copied from run {e.get('from_run')}{src} "
                                  f"({e.get('copied')} listings), not read again."))
            elif e["kind"] == "ignored":
                notes.append(("warn", f"A later {store} export ({e.get('file')}) was not used: only the first export "
                                      "for a run is added."
                                      + (" “Upload Walmart List and Run” starts a fresh run with it."
                                         if e["store"] == "walmart" else "")))
            elif e["kind"] == "failed":
                notes.append(("bad", f"The {store} export {e.get('file')} could not be used: {e.get('error')}"))
        need = waiting_for(s, run)
        started = local(run.started_at)
        waiting = need is not None and started is not None and started.date() == date.today()
        missing = need is not None
        sources = ([dict(id=r.id, when=when(r.started_at), n=n) for r, n in walmart_sources(s, run)]
                   if need == "walmart" else [])
        have = next((x for x in ("amazon", "walmart") if x != need), None)
        list_url = getattr(getattr(settings, need), "list_url", None) if need else None
        return dict(run_id=run.id, waiting=waiting, notes=notes, watching=watcher is not None, store=need,
                    have=have, list_url=list_url,
                    missing=missing, sources=sources, retry_wait=retry_wait_minutes(run.id),
                    folder=(watcher.folder if watcher and watcher.folder else export_folder(settings)),
                    problem=watcher.problem if watcher else None)

    @app.get("/runs/{run_id}/walmart-wait", response_class=HTMLResponse)
    def runs_walmart_wait(request: Request, run_id: int, s: Session = Depends(db)):
        """Polled by the banner: reload the review once the export has been added."""
        run = s.get(Run, run_id)
        if run is None:
            raise HTTPException(404, f"No run {run_id}")
        w = walmart_wait(s, run, load_settings(config_path))
        if not w["waiting"]:
            return HTMLResponse("", headers={"HX-Refresh": "true"})
        return page(request, "_walmart_wait.html", wait=w)

    def retry_wait_minutes(run_id: int) -> int | None:
        """Minutes the run waited before its blocked-Amazon retry (counted in its duration)."""
        for e in read_log(data_dir / "logs" / f"run-{run_id}.jsonl"):
            if e.get("event") == "retry_scheduled":
                return e.get("minutes")
        return None

    def _walmart_added(request: Request, status: int, error: str | None = None) -> HTMLResponse:
        if error is None:
            return HTMLResponse("", headers={"HX-Refresh": "true"})
        return page(request, "_upload_result.html", status_code=status, error=error)

    @app.post("/runs/{run_id}/walmart/copy", response_class=HTMLResponse)
    def runs_walmart_copy(request: Request, run_id: int, from_run: int = Form(...), s: Session = Depends(db)):
        """Copy another run's Walmart prices into this run (nothing is read again)."""
        if s.get(Run, run_id) is None:
            raise HTTPException(404, f"No run {run_id}")
        if current_run(s) is not None:
            return _walmart_added(request, 409, "A run is in progress; try again when it finishes.")
        try:
            copy_walmart(s, load_settings(config_path), run_id, from_run, data_dir)
        except AttachError as e:
            s.rollback()
            return _walmart_added(request, 400, f"Not copied: {e}.")
        return _walmart_added(request, 200)

    @app.post("/runs/{run_id}/{store}/upload", response_class=HTMLResponse)
    async def runs_export_upload(request: Request, run_id: int, store: str, file: UploadFile = File(...),
                                 s: Session = Depends(db)):
        """Add a Walmart or Amazon List export file to this run (no new run, no browser)."""
        if store not in ("walmart", "amazon"):
            raise HTTPException(404, f"No store {store}")
        if s.get(Run, run_id) is None:
            raise HTTPException(404, f"No run {run_id}")
        data = await file.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            return _walmart_added(request, 400, f"That file is too big to be a {store.title()} List export.")
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            return _walmart_added(request, 400, "The file is not UTF-8 text.")
        if current_run(s) is not None:
            return _walmart_added(request, 409, "A run is in progress; try again when it finishes.")
        try:
            attach_export(s, load_settings(config_path), run_id, store, text,
                          Path(file.filename or f"{store}-list.tsv").name, data_dir)
        except AttachError as e:
            s.rollback()
            return _walmart_added(request, 400, f"Not added: {e}.")
        return _walmart_added(request, 200)

    @app.post("/attention/ignore")
    def attention_ignore(note: list[str] = Form([]), back: str = Form("/"), s: Session = Depends(db)):
        """Ignore the ticked Needs attention notes: each is [option_id, message] as JSON."""
        known = ignored_keys(s)
        for raw in note:
            try:
                option_id, message = json.loads(raw)
                option_id = int(option_id)
            except (ValueError, TypeError):
                raise HTTPException(400, "bad note")
            if not isinstance(message, str) or not 0 < len(message) <= 2000:
                raise HTTPException(400, "bad note")
            if s.get(Option, option_id) is None:
                raise HTTPException(404, f"No option {option_id}")
            if (option_id, message) not in known:
                s.add(IgnoredWarning(option_id=option_id, message=message))
                known.add((option_id, message))
        s.commit()
        return RedirectResponse(back if back.startswith("/") and not back.startswith("//") else "/", status_code=303)

    @app.get("/runs/current", response_class=HTMLResponse)
    def runs_current(request: Request, shown: int | None = None, s: Session = Depends(db)):
        cr = current_run(s)
        progress = run_progress(s, cr, data_dir / "logs" / f"run-{cr.id}.jsonl") if cr else None
        newer = None
        if cr is None:
            last = latest_run(s)
            if last is not None and shown is not None and last.id > shown:
                newer = last
        return page(request, "_progress.html", progress=progress, starting=cr is None and launcher.run_active(),
                    failure=None if cr else launcher.run_failure(), newer=newer, shown=shown)

    @app.post("/runs/start", response_class=HTMLResponse)
    def runs_start(request: Request, store: str = Form(""), shown: int | None = Form(None),
                   s: Session = Depends(db)):
        if store not in ("", "amazon", "walmart"):
            raise HTTPException(400, "store must be amazon or walmart")
        if launcher.busy() or current_run(s) is not None:
            msg = "The cart step is using the browser." if launcher.carts_active() else "A run is already in progress."
            return page(request, "_progress.html", message=msg, shown=shown,
                        progress=None, starting=launcher.run_active(), failure=None, newer=None)
        launcher.start_run(store or None)
        return page(request, "_progress.html", progress=None, starting=True, failure=None, newer=None, shown=shown)

    @app.post("/exports/compare", response_class=HTMLResponse)
    async def exports_compare(request: Request, amazon: UploadFile = File(...), walmart: UploadFile = File(...),
                              s: Session = Depends(db)):
        """A run comparing exactly the two export files the user chose (no copying, no browser)."""
        def reply(status: int, error: str) -> HTMLResponse:
            return page(request, "_upload_result.html", status_code=status, error=error)

        files = {}
        for store, f in (("amazon", amazon), ("walmart", walmart)):
            name = Path(f.filename or "").name
            if not name:
                return reply(400, f"Choose a {store.title()} file.")
            data = await f.read(MAX_UPLOAD_BYTES + 1)
            if len(data) > MAX_UPLOAD_BYTES:
                return reply(400, f"{name} is too big to be a list export.")
            try:
                files[store] = (data.decode("utf-8-sig"), name)
            except UnicodeDecodeError:
                return reply(400, f"{name} is not UTF-8 text.")
        if current_run(s) is not None:
            return reply(409, "A run is in progress; try again when it finishes.")
        try:
            res = compare_files(s, load_settings(config_path), files["amazon"], files["walmart"], data_dir)
        except AttachError as e:
            s.rollback()
            return reply(400, f"Not compared: {e}.")
        return HTMLResponse("", headers={"HX-Redirect": f"/?run={res.run_id}"})

    @app.post("/login", response_class=HTMLResponse)
    def open_login(s: Session = Depends(db)):
        if launcher.busy() or current_run(s) is not None:
            return HTMLResponse('<p class="note warn">A run is using the browser profile; open it when the run finishes.</p>')
        launcher.start_login()
        return HTMLResponse('<p class="note">An Edge window opened on the Arbiter profile. Sign in or clear the check '
                            'there, close the window, then re-run the store.</p>')

    # ---- Cart step ------------------------------------------------------------------

    def get_run_or_404(s: Session, run_id: int) -> Run:
        run = s.get(Run, run_id)
        if run is None:
            raise HTTPException(404, f"No run {run_id}")
        return run

    def review_form_plan(form, s: Session, run: Run, settings):
        """Approved lines from the review form: approve=<item id>, option-<id>, qty-<id>."""
        approve: set[int] = set()
        for v in form.getlist("approve"):
            try:
                approve.add(int(v))
            except ValueError:
                raise HTTPException(400, "bad approve value")
        options = {int(k[7:]): v for k, v in form.items() if k.startswith("option-") and k[7:].isdigit()}
        qtys = {int(k[4:]): v for k, v in form.items() if k.startswith("qty-") and k[4:].isdigit()}
        items = cartstep.run_items(s, run, settings)
        lines, notes = cartstep.plan_from_form(items, approve, options, qtys, cartstep.added_rows(s, run.id))
        return items, lines, notes

    def confirm_form_plan(form, s: Session, run: Run, settings):
        """The confirmation panel's plan: base lines (line=<item>:<option>:<qty>) with the ticked
        moves and extras applied."""
        approve: set[int] = set()
        options: dict[int, str] = {}
        qtys: dict[int, str] = {}
        for v in form.getlist("line"):
            try:
                pid, oid, qty = (int(x) for x in v.split(":"))
            except ValueError:
                raise HTTPException(400, "bad plan line")
            approve.add(pid)
            options[pid], qtys[pid] = str(oid), str(qty)
        items = cartstep.run_items(s, run, settings)
        base, notes = cartstep.plan_from_form(items, approve, options, qtys, cartstep.added_rows(s, run.id))
        final, more = apply_choices(items, base, set(form.getlist("move")), set(form.getlist("extra")),
                                    settings.cashback, settings.filler.tolerance)
        return final, notes + more

    def totals_ctx(lines, settings):
        pend = cartstep.pending_from_lines(lines)
        return dict(final=sorted(lines, key=lambda l: (l.store, l.item.name.lower())), sub=subtotals(lines),
                    short=cartstep.shortfall_messages(lines, settings), urls=cartstep.cart_urls(pend, sel),
                    pend=pend)

    @app.post("/runs/{run_id}/plan", response_class=HTMLResponse)
    async def cart_plan(request: Request, run_id: int, s: Session = Depends(db)):
        """Step 3 of the approval flow: the filler pass and the confirmation panel."""
        settings = load_settings(config_path)
        run = get_run_or_404(s, run_id)
        items, lines, notes = review_form_plan(await request.form(), s, run, settings)
        result = plan_filler(items, lines, settings.minimums, settings.filler, settings.cashback)
        final, _ = apply_choices(items, lines, {m.key for m in result.moves}, set(), settings.cashback,
                                 settings.filler.tolerance)
        return page(request, "_cart_confirm.html", run=run, lines=lines, result=result, notes=notes,
                    settings=settings, latest=latest_run(s), **totals_ctx(final, settings))

    @app.post("/runs/{run_id}/plan/preview", response_class=HTMLResponse)
    async def cart_plan_preview(request: Request, run_id: int, s: Session = Depends(db)):
        settings = load_settings(config_path)
        run = get_run_or_404(s, run_id)
        final, notes = confirm_form_plan(await request.form(), s, run, settings)
        return page(request, "_cart_totals.html", settings=settings, notes=notes, **totals_ctx(final, settings))

    @app.post("/runs/{run_id}/carts", response_class=HTMLResponse)
    async def cart_add(request: Request, run_id: int, s: Session = Depends(db)):
        """Save the confirmed plan and show the cart results page with each store's cart-add URL.
        The app does not open the carts itself (user's decision 2026-12-08): the user opens the URLs
        in their own browser and marks the items added."""
        settings = load_settings(config_path)
        run = get_run_or_404(s, run_id)
        final, notes = confirm_form_plan(await request.form(), s, run, settings)
        if not final:
            return page(request, "_cart_totals.html", settings=settings,
                        notes=notes + ["Nothing to add: tick at least one item."], **totals_ctx(final, settings))
        notes += cartstep.save_plan(s, run_id, final)
        q = ("?" + urlencode({"notes": "\n".join(notes)})) if notes else ""
        return HTMLResponse("", headers={"HX-Redirect": f"/runs/{run_id}/carts{q}"})

    @app.get("/runs/{run_id}/carts", response_class=HTMLResponse)
    def cart_results(request: Request, run_id: int, notes: str = "", s: Session = Depends(db)):
        settings = load_settings(config_path)
        run = get_run_or_404(s, run_id)
        events = read_log(data_dir / "logs" / f"run-{run_id}.jsonl")
        views = cartstep.results_view(s, run, settings, sel, events)
        return page(request, "cart_results.html", run=run, views=views, active_step=launcher.carts_active(),
                    failure=launcher.carts_failure(), notes=[n for n in notes.split("\n") if n][:20],
                    has_plan=bool(cartstep.plan_rows(s, run_id)))

    @app.get("/runs/{run_id}/carts/status", response_class=HTMLResponse)
    def cart_status(run_id: int):
        if launcher.carts_active():
            return HTMLResponse('<div class="note">Adding items: Edge is open on this computer; leave it alone '
                                'until this finishes.</div>')
        return HTMLResponse("", headers={"HX-Refresh": "true"})

    @app.post("/runs/{run_id}/carts/mark-added")
    def cart_mark_added(run_id: int, store: str = Form(...), expect: str = Form(""), s: Session = Depends(db)):
        """The user opened the cart-add URL in their own browser: mark those lines added."""
        get_run_or_404(s, run_id)
        if store not in ("amazon", "walmart"):
            raise HTTPException(400, "store must be amazon or walmart")
        pend = cartstep.pending(s, run_id)
        url = cartstep.cart_urls(pend, sel)[store]
        if not pend[store] or cartstep.pending_key(pend[store]) != expect:
            return RedirectResponse(f"/runs/{run_id}/carts?" + urlencode(
                {"notes": "The plan changed since that page was shown; nothing was marked. Check the URL below."}),
                status_code=303)
        n = cartstep.mark_added(s, run_id, [(p.option_id, p.qty) for p in pend[store]])
        from arbiter.runlog import RunLog
        RunLog(data_dir / "logs" / f"run-{run_id}.jsonl").event(
            "cart_marked_added", store=store, url=url, lines=[[p.option_id, p.qty] for p in pend[store]])
        return RedirectResponse(f"/runs/{run_id}/carts?" + urlencode(
            {"notes": f"Marked {n} {store.title()} line(s) as added."}), status_code=303)

    # ---- Runs ---------------------------------------------------------------------

    @app.get("/runs", response_class=HTMLResponse)
    def runs_list(request: Request, s: Session = Depends(db)):
        runs = s.scalars(select(Run).order_by(Run.started_at.desc(), Run.id.desc())).all()
        counts: dict[int, dict[str, int]] = {}
        for run_id, tier, n in s.execute(
            select(Evaluation.run_id, Evaluation.cross_tier, func.count()).group_by(Evaluation.run_id, Evaluation.cross_tier)
        ):
            counts.setdefault(run_id, {})[tier or "none"] = n
        stores: dict[int, list[str]] = {}
        for run_id, store in s.execute(select(Observation.run_id, Observation.store).distinct()):
            stores.setdefault(run_id, []).append(store)
        return page(request, "runs.html", runs=runs, counts=counts, stores=stores, duration=fmt_duration,
                    saved=run_totals(s, load_settings(config_path)))

    @app.get("/runs/{run_id}", response_class=HTMLResponse)
    def run_detail(request: Request, run_id: int, s: Session = Depends(db)):
        run = s.get(Run, run_id)
        if run is None:
            raise HTTPException(404, f"No run {run_id}")
        events = read_log(data_dir / "logs" / f"run-{run_id}.jsonl")
        for e in events:
            e["details"] = ", ".join(f"{k}={v}" for k, v in e.items() if k not in ("ts", "event"))
        return page(request, "run_detail.html", run=run, events=events,
                    duration=fmt_duration(run.started_at, run.finished_at), retry_wait=retry_wait_minutes(run_id),
                    savings=run_savings(s, run, load_settings(config_path)))

    @app.get("/savings", response_class=HTMLResponse)
    def savings_page(request: Request, s: Session = Depends(db)):
        return page(request, "savings.html", history=savings_history(s, load_settings(config_path)))

    # ---- Amazon delivery slots ------------------------------------------------------

    @app.get("/slots", response_class=HTMLResponse)
    def slots_page(request: Request, s: Session = Depends(db)):
        from arbiter.slots import by_day, by_hour, timeline

        window = 14
        checks = timeline(s, days=window)
        names = dict(s.execute(
            select(Option.listing_id, Product.name).join(Product, Product.id == Option.product_id)
            .where(Option.store == "amazon")
        ).all())
        return page(request, "slots.html", days=by_day(checks, names), hours=by_hour(checks), window=window,
                    settings=load_settings(config_path))

    # ---- Settings -----------------------------------------------------------------

    def settings_page_ctx(values, errors, **extra) -> dict:
        return dict(fields=sf.fields(), sections=sf.sections(), values=values, defaults=sf.defaults(), errors=errors,
                    titles=sf.SECTION_TITLES, preselect_choices=sf.PRESELECT_CHOICES, show=sf.show, **extra)

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request, saved: int | None = None, reeval: int = 0,
                      reevaluated: str = "", busy: int = 0):
        try:
            values, errors = sf.form_values(load_settings(config_path)), {}
        except ValidationError as e:  # config.yaml was edited by hand into something invalid
            values, errors = sf.defaults(), sf.validation_errors(e)
            errors["settings"] = "config.yaml does not validate; the form shows the defaults. " + "; ".join(
                f"{k}: {v}" for k, v in errors.items())
        return page(request, "settings.html", **settings_page_ctx(
            values, errors, saved=saved, reeval=reeval, reevaluated=reevaluated, busy=busy))

    @app.post("/settings", response_class=HTMLResponse)
    async def settings_save(request: Request):
        raw, shown = sf.parse_form(await request.form())
        try:
            new = Settings.model_validate(raw)
        except ValidationError as e:
            return page(request, "settings.html", status_code=400,
                        **settings_page_ctx(shown, sf.validation_errors(e), saved=None, reeval=0,
                                            reevaluated="", busy=0))
        changed = sf.write_settings(config_path, new)
        reeval = int(any(f.affects_evaluations for f in changed))
        return RedirectResponse(f"/settings?saved={len(changed)}&reeval={reeval}", status_code=303)

    @app.post("/settings/reevaluate")
    def settings_reevaluate(s: Session = Depends(db)):
        if current_run(s) is not None:
            return RedirectResponse("/settings?reeval=1&busy=1", status_code=303)
        done = evaluate_runs(s, load_settings(config_path), only_missing=False)
        return RedirectResponse(f"/settings?reevaluated={len(done)}", status_code=303)

    # ---- Items ----------------------------------------------------------------------

    @app.get("/items", response_class=HTMLResponse)
    def items_page(request: Request, q: str = "", show: str = "active", s: Session = Depends(db)):
        rows = catalog.list_products(s, include_inactive=show != "active", search=q or None)
        if show == "inactive":
            rows = [i for i in rows if not i.active]
        return page(request, "items.html", items=rows, q=q, show=show, import_result=None)

    @app.get("/items/export.csv")
    def items_export(s: Session = Depends(db)):
        return Response(catalog.export_csv(s), media_type="text/csv",
                        headers={"Content-Disposition": 'attachment; filename="arbiter-items.csv"'})

    @app.post("/items/import", response_class=HTMLResponse)
    async def items_import(request: Request, file: UploadFile = File(...), s: Session = Depends(db)):
        try:
            text = (await file.read()).decode("utf-8-sig")
        except UnicodeDecodeError:
            res = catalog.ImportResult(errors=["the file is not UTF-8 text"])
        else:
            res = catalog.import_csv(s, text)
        status = 200 if res.ok else 400
        return page(request, "items.html", status_code=status, items=catalog.list_products(s, include_inactive=False),
                    q="", show="active", import_result=res)

    @app.get("/items/new", response_class=HTMLResponse)
    def item_new(request: Request):
        return page(request, "item_new.html")

    def listing_in_use(s: Session, store: str, listing: str) -> Option | None:
        return catalog.find_option(s, store, listing) if listing else None

    @app.post("/items/fetch", response_class=HTMLResponse)
    def item_fetch(request: Request, amazon: str = Form(""), walmart: str = Form(""), manual: str = Form(""),
                   s: Session = Depends(db)):
        try:
            asin = catalog.extract_asin(amazon) if amazon.strip() else ""
            wid = catalog.extract_walmart_id(walmart) if walmart.strip() else ""
        except ValueError as e:
            return page(request, "_fetch_error.html", error=str(e))
        if not asin and not wid:
            return page(request, "_fetch_error.html", error="Paste an Amazon link, a Walmart link, or both.")
        for store, listing in (("amazon", asin), ("walmart", wid)):
            used = listing_in_use(s, store, listing)
            if used is not None:
                return page(request, "_fetch_error.html", item=used.product,
                            error=f"This {store.title()} listing is already used by item {used.product_id}: "
                                  f"{used.product.name}. Add other sizes on that item's page.")
        values = {"amazon_listing": asin, "walmart_listing": wid, "amazon_qty": 1, "walmart_qty": 1}
        if manual or not asin:
            return page(request, "_item_confirm.html", values=values, fetched=None, errors=[])
        if not is_local(request):
            return PlainTextResponse(LOCAL_ONLY_TEXT + " Use \"Enter details by hand\" instead.", status_code=403)
        if launcher.busy() or current_run(s) is not None:
            return page(request, "_fetch_error.html", error="A run is using the browser right now; fetch when it finishes, "
                                                           "or enter the details by hand.", asin=asin, wid=wid)
        job = launcher.start_fetch(asin, wid)
        return page(request, "_fetch_wait.html", job=job)

    @app.get("/items/fetch/{job}", response_class=HTMLResponse)
    def item_fetch_status(request: Request, job: str):
        st = launcher.fetch_status(job)
        if st.state == "running":
            return page(request, "_fetch_wait.html", job=job)
        if st.state == "failed":
            return page(request, "_fetch_error.html", error=st.error)
        f = FetchResult.from_dict(st.result)
        values = {
            "name": f.amazon.title or "", "amazon_listing": f.amazon_asin, "walmart_listing": f.walmart_item_id,
            "amazon_size": f.amazon.size or "", "walmart_size": "",  # Walmart size: typed by the user
            "size_unit": f.amazon.unit or "", "amazon_qty": 1, "walmart_qty": 1,
        }
        return page(request, "_item_confirm.html", values=values, fetched=f, errors=[])

    @app.post("/items", response_class=HTMLResponse)
    def item_create(request: Request, s: Session = Depends(db), sizes_ok: str = Form(""),
                    name: str = Form(""), category: str = Form(""), size_unit: str = Form(""), notes: str = Form(""),
                    amazon_listing: str = Form(""), amazon_size: str = Form(""), amazon_qty: str = Form("1"),
                    walmart_listing: str = Form(""), walmart_size: str = Form(""), walmart_qty: str = Form("1")):
        values = dict(name=name, category=category, size_unit=size_unit, notes=notes,
                      amazon_listing=amazon_listing, amazon_size=amazon_size, amazon_qty=amazon_qty,
                      walmart_listing=walmart_listing, walmart_size=walmart_size, walmart_qty=walmart_qty)
        errors: list[str] = []
        if not sizes_ok:
            errors.append("Tick the box to confirm the sizes are right.")
        else:
            try:
                pdata = catalog.ProductIn.model_validate(dict(name=name, category=category, size_unit=size_unit, notes=notes))
                options = [
                    catalog.OptionIn.model_validate(dict(store=store, listing_id=values[f"{store}_listing"],
                                                         size=values[f"{store}_size"], qty=values[f"{store}_qty"]))
                    for store in catalog.STORES if values[f"{store}_listing"].strip()
                ]
                item = catalog.add_product(s, pdata, options)
                return RedirectResponse(f"/items/{item.id}", status_code=303)
            except ValidationError as e:
                errors = _validation_errors(e)
            except ValueError as e:
                errors = [str(e)]
        return page(request, "item_new.html", status_code=400, values=values, errors=errors)

    @app.get("/items/{item_id}", response_class=HTMLResponse)
    def item_detail(request: Request, item_id: int, s: Session = Depends(db), option_errors: str = ""):
        item = get_item_or_404(s, item_id)
        option_ids = [o.id for o in item.options]
        observations = s.execute(
            select(Observation, Run, Option).join(Run, Run.id == Observation.run_id)
            .join(Option, Option.id == Observation.option_id)
            .where(Observation.option_id.in_(option_ids)).order_by(Run.started_at.desc(), Option.store, Option.id)
        ).all() if option_ids else []
        latest = s.execute(
            select(Evaluation, Run).join(Run, Run.id == Evaluation.run_id)
            .where(Evaluation.product_id == item_id).order_by(Run.started_at.desc()).limit(1)
        ).first()
        ignored = s.execute(
            select(IgnoredWarning, Option).join(Option, Option.id == IgnoredWarning.option_id)
            .where(Option.product_id == item_id).order_by(IgnoredWarning.created_at)
        ).all()
        settings = load_settings(config_path)
        all_time_low = False
        if latest is not None and (u := winner_unit_of(latest[0])) is not None:
            all_time_low = is_all_time_low(u, all_past_units(s, latest[1], item_id))
        return page(request, "item_detail.html", item=item, observations=observations, latest=latest,
                    chart=item_chart_data(s, item), all_time_low=all_time_low,
                    urls={o.id: product_url(sel, o) for o in item.options}, warnings_of=warnings_of,
                    ignored=ignored, settings=settings, thresholds=thresholds(item, settings),
                    option_errors=[e for e in option_errors.split("\n") if e][:5])

    def back_to_item(item_id: int, errors: list[str] | None = None) -> RedirectResponse:
        q = ("?" + urlencode({"option_errors": "\n".join(errors)})) if errors else ""
        return RedirectResponse(f"/items/{item_id}{q}#options", status_code=303)

    @app.post("/items/{item_id}/options")
    def option_add(item_id: int, store: str = Form(""), listing: str = Form(""), size: str = Form(""),
                   qty: str = Form("1"), role: str = Form("other"), s: Session = Depends(db)):
        get_item_or_404(s, item_id)
        try:
            catalog.add_option(s, item_id, catalog.OptionIn.model_validate(
                dict(store=store, listing_id=listing, size=size, qty=qty, role=role)))
        except ValidationError as e:
            s.rollback()
            return back_to_item(item_id, _validation_errors(e))
        except ValueError as e:
            s.rollback()
            return back_to_item(item_id, [str(e)])
        return back_to_item(item_id)

    def get_option_or_404(s: Session, option_id: int) -> Option:
        o = s.get(Option, option_id)
        if o is None:
            raise HTTPException(404, f"No option {option_id}")
        return o

    @app.post("/options/{option_id}/edit")
    def option_edit(option_id: int, size: str = Form(""), qty: str = Form("1"), role: str = Form("other"),
                    active: str = Form(""), s: Session = Depends(db)):
        o = get_option_or_404(s, option_id)
        item_id = o.product_id
        try:
            catalog.update_option(s, option_id, size=size, qty=qty, role=role, active=active == "1")
        except ValidationError as e:
            s.rollback()
            return back_to_item(item_id, _validation_errors(e))
        except ValueError as e:
            s.rollback()
            return back_to_item(item_id, [str(e)])
        return back_to_item(item_id)

    @app.post("/options/{option_id}/delete")
    def option_delete(option_id: int, confirm: str = Form(""), s: Session = Depends(db)):
        o = get_option_or_404(s, option_id)
        item_id = o.product_id
        if confirm != "delete":
            raise HTTPException(400, "Removing a listing needs confirmation")
        try:
            catalog.delete_option(s, option_id)
        except ValueError as e:
            return back_to_item(item_id, [str(e)])
        return back_to_item(item_id)

    @app.post("/items/{item_id}/unignore")
    def item_unignore(item_id: int, option_id: int = Form(...), message: str = Form(...), s: Session = Depends(db)):
        """Show an ignored note again."""
        get_item_or_404(s, item_id)
        s.execute(delete(IgnoredWarning).where(IgnoredWarning.option_id == option_id,
                                               IgnoredWarning.message == message))
        s.commit()
        return RedirectResponse(f"/items/{item_id}", status_code=303)

    @app.get("/items/{item_id}/edit", response_class=HTMLResponse)
    def item_edit(request: Request, item_id: int, s: Session = Depends(db)):
        item = get_item_or_404(s, item_id)
        values = {f: getattr(item, f) for f in ITEM_FIELDS}
        return page(request, "item_edit.html", item=item, values=values, errors=[],
                    defaults=load_settings(config_path).sizes)

    @app.post("/items/{item_id}/edit", response_class=HTMLResponse)
    def item_update(request: Request, item_id: int, s: Session = Depends(db),
                    name: str = Form(""), category: str = Form(""), size_unit: str = Form(""),
                    suggest_larger_threshold: str = Form(""), suggest_smaller_threshold: str = Form(""),
                    notes: str = Form("")):
        item = get_item_or_404(s, item_id)
        values = dict(name=name, category=category, size_unit=size_unit, notes=notes,
                      suggest_larger_threshold=suggest_larger_threshold,
                      suggest_smaller_threshold=suggest_smaller_threshold)
        try:
            data = catalog.ProductIn.model_validate({**values, "active": item.active})
            for k, v in data.model_dump().items():
                setattr(item, k, v)
            s.commit()
            return RedirectResponse(f"/items/{item.id}", status_code=303)
        except ValidationError as e:
            errors = _validation_errors(e)
        s.rollback()
        return page(request, "item_edit.html", status_code=400, item=item, values=values, errors=errors,
                    defaults=load_settings(config_path).sizes)

    @app.post("/items/{item_id}/active")
    def item_set_active(item_id: int, active: str = Form(...), s: Session = Depends(db)):
        get_item_or_404(s, item_id)
        catalog.set_active(s, item_id, active == "1")
        return RedirectResponse(f"/items/{item_id}", status_code=303)

    @app.post("/items/{item_id}/delete")
    def item_delete(item_id: int, confirm: str = Form(""), s: Session = Depends(db)):
        get_item_or_404(s, item_id)
        if confirm != "delete":
            raise HTTPException(400, "Deleting needs confirmation")
        catalog.delete_product(s, item_id)
        return RedirectResponse("/items", status_code=303)

    # ---- MCP + OAuth 2.1 (dual auth) ------------------------------------------------
    from arbiter.mcp_auth import load_static_token_hash, parse_scrypt_hash
    from arbiter.mcp_oauth import (
        OAuthServer,
        load_or_create_signing_key,
        load_public_url,
        load_static_client,
    )
    from arbiter.mcp_server import register_mcp_routes

    if mcp_token_hash is None:
        parsed_hash = load_static_token_hash()
    elif mcp_token_hash == "":
        parsed_hash = None
    else:
        parsed_hash = parse_scrypt_hash(mcp_token_hash)

    oauth = oauth_server
    if oauth is None:
        public_url = load_public_url(data_dir)
        if public_url:
            oauth = OAuthServer(
                public_url=public_url,
                signing_key=load_or_create_signing_key(data_dir),
                store_path=data_dir / "oauth_store.json",
                static_client=load_static_client(data_dir),
            )

    register_mcp_routes(
        app,
        session_factory=SessionLocal,
        config_path=config_path,
        data_dir=data_dir,
        selectors=sel,
        static_token_hash=parsed_hash,
        oauth_server=oauth,
    )

    return app
