"""The local web app: Review, Items, Item detail and Runs pages (FastAPI + Jinja2 + HTMX)."""
from __future__ import annotations

import json
import re
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Iterator
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, sessionmaker
from starlette.middleware.trustedhost import TrustedHostMiddleware

from arbiter import items as catalog
from arbiter.config import DATA_DIR, DEFAULT_CONFIG_PATH, DEFAULT_DB_PATH, load_settings
from arbiter.db import make_engine, upgrade
from arbiter.db.models import Evaluation, IgnoredWarning, Item, Observation, Run
from arbiter.fetchitem import FetchResult
from arbiter.review import (
    CROSS_LABEL, HIST_LABEL, UNIT_LABEL, build_review, current_run, fmt_duration, ignored_keys, latest_run, local,
    product_urls, read_log, run_progress, warnings_of,
)
from arbiter.savings import run_savings, run_totals, savings_history
from arbiter.stores.base import ParseError
from arbiter.stores.walmart_file import parse_walmart_list_file
from arbiter.web.jobs import Launcher

HERE = Path(__file__).resolve().parent
LOOPBACK = ("127.0.0.1", "localhost")
MAX_UPLOAD_BYTES = 2_000_000
ITEM_FIELDS = ("name", "category", "amazon_asin", "walmart_item_id", "amazon_size", "walmart_size",
               "size_unit", "default_qty", "notes")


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
) -> FastAPI:
    from arbiter.stores.base import load_selectors

    db_path, config_path, data_dir = Path(db_path), Path(config_path), Path(data_dir)
    upgrade(db_path)
    SessionLocal = sessionmaker(make_engine(db_path), expire_on_commit=False)
    launcher = launcher or Launcher(db_path, config_path, data_dir)
    sel = selectors or load_selectors()

    app = FastAPI(title="Grocery Price Arbiter", docs_url=None, redoc_url=None, openapi_url=None)
    # Only answer to this computer's own names (stops DNS-rebinding pages from reaching the app).
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts or list(LOOPBACK))

    @app.middleware("http")
    async def same_origin_only(request: Request, call_next):
        """Refuse state-changing requests sent by other websites open in the browser."""
        if request.method not in ("GET", "HEAD", "OPTIONS"):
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

    def db() -> Iterator[Session]:
        with SessionLocal() as s:
            yield s

    def page(request: Request, name: str, status_code: int = 200, **ctx) -> HTMLResponse:
        return templates.TemplateResponse(request, name, ctx, status_code=status_code)

    def get_item_or_404(s: Session, item_id: int) -> Item:
        item = s.get(Item, item_id)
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
        return page(request, "review.html", review=rv, settings=settings,
                    saved_to_date=savings_history(s, settings).total)

    @app.post("/attention/ignore")
    def attention_ignore(note: list[str] = Form([]), back: str = Form("/"), s: Session = Depends(db)):
        """Ignore the ticked Needs attention notes: each is [item_id, store, message] as JSON."""
        known = ignored_keys(s)
        for raw in note:
            try:
                item_id, store, message = json.loads(raw)
                item_id = int(item_id)
            except (ValueError, TypeError):
                raise HTTPException(400, "bad note")
            if store not in ("amazon", "walmart") or not isinstance(message, str) or not 0 < len(message) <= 2000:
                raise HTTPException(400, "bad note")
            get_item_or_404(s, item_id)
            if (item_id, store, message) not in known:
                s.add(IgnoredWarning(item_id=item_id, store=store, message=message))
                known.add((item_id, store, message))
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
        if launcher.run_active() or current_run(s) is not None:
            return page(request, "_progress.html", message="A run is already in progress.", shown=shown,
                        progress=None, starting=launcher.run_active(), failure=None, newer=None)
        launcher.start_run(store or None)
        return page(request, "_progress.html", progress=None, starting=True, failure=None, newer=None, shown=shown)

    @app.post("/runs/upload-walmart", response_class=HTMLResponse)
    async def runs_upload_walmart(request: Request, file: UploadFile = File(...), store: str = Form(""),
                                  s: Session = Depends(db)):
        """Start a run whose Walmart prices come from the list file the user exported."""
        def reply(status: int, **ctx) -> HTMLResponse:
            return page(request, "_upload_result.html", status_code=status, **ctx)

        if store == "amazon":
            return reply(400, error="Choose Both stores or Walmart only to use a Walmart List file.")
        if store not in ("", "walmart"):
            raise HTTPException(400, "store must be amazon or walmart")
        data = await file.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            return reply(400, error="That file is too big to be a Walmart List export.")
        name = Path(file.filename or "walmart-list.tsv").name
        try:
            read = parse_walmart_list_file(data.decode("utf-8-sig"), name)
        except UnicodeDecodeError:
            return reply(400, error="The file is not UTF-8 text.")
        except ParseError as e:
            return reply(400, error=f"Not used: {e}.")
        if launcher.run_active() or current_run(s) is not None:
            return reply(409, error="A run is already in progress; upload the file again when it finishes.")

        saved = data_dir / "uploads" / f"{datetime.now():%Y%m%dT%H%M%S}_{re.sub(r'[^A-Za-z0-9._-]', '_', name)}"
        saved.parent.mkdir(parents=True, exist_ok=True)
        saved.write_bytes(data)
        tracked = catalog.list_items(s, include_inactive=False)
        missing = [i for i in tracked if i.walmart_item_id not in read.offers]
        launcher.start_run(store or None, walmart_file=saved)
        return reply(200, read=read, filename=name, missing=missing, tracked=len(tracked), both=store == "")

    @app.post("/login", response_class=HTMLResponse)
    def open_login(s: Session = Depends(db)):
        if launcher.run_active() or current_run(s) is not None:
            return HTMLResponse('<p class="note warn">A run is using the browser profile; open it when the run finishes.</p>')
        launcher.start_login()
        return HTMLResponse('<p class="note">An Edge window opened on the Arbiter profile. Sign in or clear the check '
                            'there, close the window, then re-run the store.</p>')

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
                    duration=fmt_duration(run.started_at, run.finished_at),
                    savings=run_savings(s, run, load_settings(config_path)))

    @app.get("/savings", response_class=HTMLResponse)
    def savings_page(request: Request, s: Session = Depends(db)):
        return page(request, "savings.html", history=savings_history(s, load_settings(config_path)))

    # ---- Items --------------------------------------------------------------------

    @app.get("/items", response_class=HTMLResponse)
    def items_page(request: Request, q: str = "", show: str = "active", s: Session = Depends(db)):
        rows = catalog.list_items(s, include_inactive=show != "active", search=q or None)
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
        return page(request, "items.html", status_code=status, items=catalog.list_items(s, include_inactive=False),
                    q="", show="active", import_result=res)

    @app.get("/items/new", response_class=HTMLResponse)
    def item_new(request: Request):
        return page(request, "item_new.html")

    @app.post("/items/fetch", response_class=HTMLResponse)
    def item_fetch(request: Request, amazon: str = Form(""), walmart: str = Form(""), manual: str = Form(""),
                   s: Session = Depends(db)):
        try:
            asin, wid = catalog.extract_asin(amazon), catalog.extract_walmart_id(walmart)
        except ValueError as e:
            return page(request, "_fetch_error.html", error=str(e))
        existing = catalog.find_pair(s, asin, wid)
        if existing is not None:
            return page(request, "_fetch_error.html", error=f"This pair is already item {existing.id}: {existing.name}",
                        item=existing)
        if manual:
            return page(request, "_item_confirm.html", values={"amazon_asin": asin, "walmart_item_id": wid},
                        fetched=None, errors=[])
        if launcher.run_active() or current_run(s) is not None:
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
            "name": f.amazon.title or "", "amazon_asin": f.amazon_asin, "walmart_item_id": f.walmart_item_id,
            "amazon_size": f.amazon.size or "", "walmart_size": "",  # Walmart size: typed by the user
            "size_unit": f.amazon.unit or "", "default_qty": 1,
        }
        return page(request, "_item_confirm.html", values=values, fetched=f, errors=[])

    @app.post("/items", response_class=HTMLResponse)
    def item_create(request: Request, s: Session = Depends(db), sizes_ok: str = Form(""),
                    name: str = Form(""), category: str = Form(""), amazon_asin: str = Form(""),
                    walmart_item_id: str = Form(""), amazon_size: str = Form(""), walmart_size: str = Form(""),
                    size_unit: str = Form(""), default_qty: str = Form("1"), notes: str = Form("")):
        values = dict(name=name, category=category, amazon_asin=amazon_asin, walmart_item_id=walmart_item_id,
                      amazon_size=amazon_size, walmart_size=walmart_size, size_unit=size_unit,
                      default_qty=default_qty, notes=notes)
        errors: list[str] = []
        if not sizes_ok:
            errors.append("Tick the box to confirm both sizes are right.")
        else:
            try:
                item = catalog.add_item(s, catalog.ItemIn.model_validate(values))
                return RedirectResponse(f"/items/{item.id}", status_code=303)
            except ValidationError as e:
                errors = _validation_errors(e)
            except ValueError as e:
                errors = [str(e)]
        return page(request, "item_new.html", status_code=400, values=values, errors=errors)

    @app.get("/items/{item_id}", response_class=HTMLResponse)
    def item_detail(request: Request, item_id: int, s: Session = Depends(db)):
        item = get_item_or_404(s, item_id)
        observations = s.execute(
            select(Observation, Run).join(Run, Run.id == Observation.run_id)
            .where(Observation.item_id == item_id).order_by(Run.started_at.desc(), Observation.store)
        ).all()
        latest = s.execute(
            select(Evaluation, Run).join(Run, Run.id == Evaluation.run_id)
            .where(Evaluation.item_id == item_id).order_by(Run.started_at.desc()).limit(1)
        ).first()
        a_url, w_url = product_urls(sel, item)
        ignored = s.scalars(select(IgnoredWarning).where(IgnoredWarning.item_id == item_id)
                            .order_by(IgnoredWarning.created_at)).all()
        return page(request, "item_detail.html", item=item, observations=observations, latest=latest,
                    amazon_url=a_url, walmart_url=w_url, warnings_of=warnings_of, ignored=ignored,
                    settings=load_settings(config_path))

    @app.post("/items/{item_id}/unignore")
    def item_unignore(item_id: int, store: str = Form(...), message: str = Form(...), s: Session = Depends(db)):
        """Show an ignored note again."""
        get_item_or_404(s, item_id)
        s.execute(delete(IgnoredWarning).where(IgnoredWarning.item_id == item_id, IgnoredWarning.store == store,
                                               IgnoredWarning.message == message))
        s.commit()
        return RedirectResponse(f"/items/{item_id}", status_code=303)

    @app.get("/items/{item_id}/edit", response_class=HTMLResponse)
    def item_edit(request: Request, item_id: int, s: Session = Depends(db)):
        item = get_item_or_404(s, item_id)
        values = {f: getattr(item, f) for f in ITEM_FIELDS}
        return page(request, "item_edit.html", item=item, values=values, errors=[])

    @app.post("/items/{item_id}/edit", response_class=HTMLResponse)
    def item_update(request: Request, item_id: int, s: Session = Depends(db),
                    name: str = Form(""), category: str = Form(""), amazon_asin: str = Form(""),
                    walmart_item_id: str = Form(""), amazon_size: str = Form(""), walmart_size: str = Form(""),
                    size_unit: str = Form(""), default_qty: str = Form("1"), notes: str = Form("")):
        item = get_item_or_404(s, item_id)
        values = dict(name=name, category=category, amazon_asin=amazon_asin, walmart_item_id=walmart_item_id,
                      amazon_size=amazon_size, walmart_size=walmart_size, size_unit=size_unit,
                      default_qty=default_qty, notes=notes)
        try:
            catalog.update_item(s, item_id, **values)
            return RedirectResponse(f"/items/{item.id}", status_code=303)
        except ValidationError as e:
            errors = _validation_errors(e)
        except ValueError as e:
            errors = [str(e)]
        s.rollback()
        return page(request, "item_edit.html", status_code=400, item=item, values=values, errors=errors)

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
        catalog.delete_item(s, item_id)
        return RedirectResponse("/items", status_code=303)

    return app
