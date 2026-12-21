"""`arbiter` command line (Typer)."""
from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Optional

import typer
from pydantic import ValidationError

from arbiter import items as catalog
from arbiter.config import DATA_DIR as DATA_DIR_DEFAULT
from arbiter.config import DEFAULT_CONFIG_PATH, DEFAULT_DB_PATH, load_settings
from arbiter.db import open_session, upgrade

app = typer.Typer(help="Grocery Price Arbiter", no_args_is_help=True)
items_app = typer.Typer(help="Manage the item catalog", no_args_is_help=True)
db_app = typer.Typer(help="Database maintenance", no_args_is_help=True)
app.add_typer(items_app, name="items")
app.add_typer(db_app, name="db")

DbOpt = typer.Option(DEFAULT_DB_PATH, "--db", help="SQLite database file", envvar="ARBITER_DB")


def _fail(msg: str) -> None:
    typer.secho(msg, fg=typer.colors.RED, err=True)
    raise typer.Exit(1)


def _fmt_validation(e: ValidationError) -> str:
    return "; ".join(f"{'.'.join(map(str, err['loc']))}: {err['msg']}" for err in e.errors())


@db_app.command("upgrade")
def db_upgrade(db: Path = DbOpt):
    """Create the database or apply pending migrations."""
    upgrade(db)
    typer.echo(f"Database is up to date: {db}")


def _size(o) -> str:
    return f"{o.size.normalize():f}" + (f" x{o.qty}" if o.qty != 1 else "")


@items_app.command("list")
def items_list(
    db: Path = DbOpt,
    active_only: bool = typer.Option(False, "--active-only"),
    search: Optional[str] = typer.Option(None, "--search", "-s"),
):
    """List items with their preferred listings."""
    with open_session(db) as s:
        rows = catalog.list_products(s, include_inactive=not active_only, search=search)
        if not rows:
            typer.echo("No items.")
            return
        typer.echo(f"{'ID':>4}  {'ACT':3}  {'AMAZON':10} {'SIZE':>7}  {'WALMART':>12} {'SIZE':>7}  {'UNIT':5}  {'OTHER':>5}  NAME")
        for it in rows:
            a, w = it.preferred("amazon"), it.preferred("walmart")
            others = sum(1 for o in it.options if o.role != "preferred")
            typer.echo(
                f"{it.id:>4}  {'yes' if it.active else 'no':3}  {a.listing_id if a else '-':10} {_size(a) if a else '':>7}  "
                f"{w.listing_id if w else '-':>12} {_size(w) if w else '':>7}  {it.size_unit:5}  {others:>5}  {it.name}"
            )


@items_app.command("show")
def items_show(item_id: int, db: Path = DbOpt):
    """Show one item and its store listings."""
    with open_session(db) as s:
        try:
            it = catalog.get_product(s, item_id)
        except LookupError as e:
            _fail(str(e))
        for c in ("id", *catalog.PRODUCT_FIELDS, "created_at"):
            typer.echo(f"{c:26} {getattr(it, c)}")
        typer.echo("listings:")
        for o in it.options:
            typer.echo(f"  option {o.id:>4}  {o.store:7} {o.listing_id:>12}  size {_size(o):>8}  {o.role:9}"
                       f"{'' if o.active else '  (inactive)'}")


@items_app.command("add")
def items_add(
    name: str = typer.Option(..., "--name"),
    unit: str = typer.Option(..., "--unit", help="oz, fl_oz or count"),
    amazon: Optional[str] = typer.Option(None, "--amazon", help="Preferred Amazon ASIN or product URL"),
    amazon_size: Optional[Decimal] = typer.Option(None, "--amazon-size", parser=Decimal),
    walmart: Optional[str] = typer.Option(None, "--walmart", help="Preferred Walmart item ID or product URL"),
    walmart_size: Optional[Decimal] = typer.Option(None, "--walmart-size", parser=Decimal),
    qty: int = typer.Option(1, "--qty", help="Usual quantity of each listing"),
    category: Optional[str] = typer.Option(None, "--category"),
    notes: Optional[str] = typer.Option(None, "--notes"),
    db: Path = DbOpt,
):
    """Add an item with its preferred listing at one or both stores (sizes in the unit: oz, fl_oz or total count)."""
    try:
        data = catalog.ProductIn(name=name, size_unit=unit, category=category, notes=notes)
        options = []
        for store, listing, size in (("amazon", amazon, amazon_size), ("walmart", walmart, walmart_size)):
            if listing:
                if size is None:
                    _fail(f"--{store}-size is required with --{store}")
                options.append(catalog.OptionIn(store=store, listing_id=listing, size=size, qty=qty))
    except ValidationError as e:
        _fail(_fmt_validation(e))
    with open_session(db) as s:
        try:
            it = catalog.add_product(s, data, options)
        except ValueError as e:
            _fail(str(e))
        typer.echo(f"Added item {it.id}: {it.name}")


@items_app.command("edit")
def items_edit(
    item_id: int,
    name: Optional[str] = typer.Option(None, "--name"),
    unit: Optional[str] = typer.Option(None, "--unit"),
    category: Optional[str] = typer.Option(None, "--category"),
    notes: Optional[str] = typer.Option(None, "--notes"),
    larger: Optional[str] = typer.Option(None, "--suggest-larger", help="e.g. 0.25 or 25%; 'default' to clear"),
    smaller: Optional[str] = typer.Option(None, "--suggest-smaller", help="e.g. 0 or 0%; 'default' to clear"),
    db: Path = DbOpt,
):
    """Change an item's own fields (listings: see option-add / option-edit)."""
    with open_session(db) as s:
        try:
            it = catalog.get_product(s, item_id)
            if larger == "default":
                it.suggest_larger_threshold, larger = None, None
            if smaller == "default":
                it.suggest_smaller_threshold, smaller = None, None
            it = catalog.update_product(s, item_id, name=name, size_unit=unit, category=category, notes=notes,
                                        suggest_larger_threshold=larger, suggest_smaller_threshold=smaller)
        except ValidationError as e:
            _fail(_fmt_validation(e))
        except (LookupError, ValueError) as e:
            _fail(str(e))
        typer.echo(f"Updated item {it.id}: {it.name}")


@items_app.command("option-add")
def option_add(
    item_id: int,
    store: str = typer.Option(..., "--store", help="amazon or walmart"),
    listing: str = typer.Option(..., "--listing", help="ASIN, Walmart item ID or product URL"),
    size: Decimal = typer.Option(..., "--size", parser=Decimal),
    qty: int = typer.Option(1, "--qty"),
    role: str = typer.Option("other", "--role", help="preferred or other"),
    db: Path = DbOpt,
):
    """Add a store listing (another size, or a store not listed yet) to an item."""
    with open_session(db) as s:
        try:
            o = catalog.add_option(s, item_id, catalog.OptionIn(store=store, listing_id=listing, size=size,
                                                                qty=qty, role=role))
        except ValidationError as e:
            _fail(_fmt_validation(e))
        except (LookupError, ValueError) as e:
            _fail(str(e))
        typer.echo(f"Added option {o.id} to item {item_id}: {o.store} {o.listing_id}, {o.role}")


@items_app.command("option-edit")
def option_edit(
    option_id: int,
    size: Optional[Decimal] = typer.Option(None, "--size", parser=Decimal),
    qty: Optional[int] = typer.Option(None, "--qty"),
    role: Optional[str] = typer.Option(None, "--role", help="preferred or other"),
    active: Optional[bool] = typer.Option(None, "--active/--inactive"),
    db: Path = DbOpt,
):
    """Change one listing's size, quantity, role or active flag."""
    with open_session(db) as s:
        try:
            o = catalog.update_option(s, option_id, size=size, qty=qty, role=role, active=active)
        except ValidationError as e:
            _fail(_fmt_validation(e))
        except (LookupError, ValueError) as e:
            _fail(str(e))
        typer.echo(f"Updated option {o.id}: {o.store} {o.listing_id}, size {o.size}, {o.role}")


@items_app.command("option-remove")
def option_remove(
    option_id: int,
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation"),
    db: Path = DbOpt,
):
    """Remove a listing from its item, with its price history."""
    with open_session(db) as s:
        try:
            o = catalog.get_option(s, option_id)
            if not yes:
                typer.confirm(f"Remove {o.store} listing {o.listing_id} from {o.product.name} and its history?", abort=True)
            catalog.delete_option(s, option_id)
        except (LookupError, ValueError) as e:
            _fail(str(e))
        typer.echo(f"Removed option {option_id}")


@items_app.command("deactivate")
def items_deactivate(item_id: int, db: Path = DbOpt):
    """Stop tracking an item but keep its history."""
    with open_session(db) as s:
        try:
            it = catalog.set_active(s, item_id, False)
        except LookupError as e:
            _fail(str(e))
        typer.echo(f"Deactivated item {it.id}: {it.name}")


@items_app.command("activate")
def items_activate(item_id: int, db: Path = DbOpt):
    """Resume tracking a deactivated item."""
    with open_session(db) as s:
        try:
            it = catalog.set_active(s, item_id, True)
        except LookupError as e:
            _fail(str(e))
        typer.echo(f"Activated item {it.id}: {it.name}")


@items_app.command("delete")
def items_delete(
    item_id: int,
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation"),
    db: Path = DbOpt,
):
    """Delete an item and all of its price history."""
    with open_session(db) as s:
        try:
            it = catalog.get_product(s, item_id)
        except LookupError as e:
            _fail(str(e))
        if not yes:
            typer.confirm(f"Delete item {it.id} ({it.name}), its listings and all their history?", abort=True)
        catalog.delete_product(s, item_id)
        typer.echo(f"Deleted item {item_id}")


@items_app.command("import")
def items_import(file: Path = typer.Argument(..., exists=True, dir_okay=False), db: Path = DbOpt):
    """Import items from the per-listing CSV (the format `items export` writes)."""
    with open_session(db) as s:
        res = catalog.import_csv_file(s, file)
    if not res.ok:
        typer.secho("Import failed; nothing was saved:", fg=typer.colors.RED, err=True)
        for e in res.errors:
            typer.secho(f"  {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)
    typer.echo(f"Imported {res.added} new, {res.updated} updated item(s); "
               f"{res.options_added} listing(s) added, {res.options_updated} updated.")


@items_app.command("export")
def items_export(
    file: Optional[Path] = typer.Argument(None, help="Output file (stdout if omitted)"),
    db: Path = DbOpt,
):
    """Export all items as CSV, one row per store listing."""
    with open_session(db) as s:
        text = catalog.export_csv(s)
    if file is None:
        typer.echo(text, nl=False)
    else:
        file.write_text(text, encoding="utf-8", newline="")
        typer.echo(f"Exported to {file}")


def _parse_ids(text: Optional[str]) -> list[int] | None:
    if not text:
        return None
    try:
        return [int(x) for x in text.replace(" ", "").split(",") if x]
    except ValueError:
        _fail("--items takes item IDs separated by commas, e.g. 3,7")


@app.command()
def login(config: Path = typer.Option(DEFAULT_CONFIG_PATH, "--config")):
    """Open the app's browser profile so you can sign in and set the delivery address."""
    from arbiter.browser.profile import login as browser_login
    from arbiter.runlock import AlreadyRunning, RunLock
    from arbiter.stores.base import load_selectors

    settings = load_settings(config)
    sel = load_selectors()
    typer.echo(
        "Opening the Arbiter browser profile with Amazon and Walmart tabs.\n"
        "  1. Sign in to Amazon and set the delivery address (top-left 'Deliver to').\n"
        "  2. Sign in to Walmart and choose Delivery with your address.\n"
        "  3. Close the browser window when done."
    )
    try:
        with RunLock(what="login"):
            browser_login(settings.browser, [sel["amazon"]["home_url"], sel["walmart"]["home_url"]])
    except AlreadyRunning as e:
        _fail(str(e))
    typer.echo("Browser closed. Sessions are saved in the profile.")


def _money(v) -> str:
    return "-" if v is None else f"${v:.2f}"


def _print_run_table(s, run_id: int) -> None:
    from sqlalchemy import select as sa_select
    from arbiter.db.models import Observation, Option, Product

    rows = s.execute(
        sa_select(Observation, Option, Product).join(Option, Option.id == Observation.option_id)
        .join(Product, Product.id == Option.product_id)
        .where(Observation.run_id == run_id).order_by(Product.id, Option.store, Option.id)
    ).all()
    for obs, opt, item in rows:
        if not obs.available:
            detail = "not available"
        else:
            parts = [f"price {_money(obs.list_price)}"]
            if obs.sns_price is not None:
                parts.append(f"S&S {_money(obs.sns_price)}")
            if obs.coupon_type == "pct":
                parts.append(f"coupon {obs.coupon_value * 100:g}%" + (
                    " (S&S only)" if obs.coupon_applies_to_cart is False else " (also S&S)" if obs.coupon_applies_to_sns else ""))
            elif obs.coupon_type == "amount":
                parts.append(f"coupon {_money(obs.coupon_value)}" + (" (also S&S)" if obs.coupon_applies_to_sns else ""))
            if obs.walmart_cash:
                parts.append(f"Walmart Cash {_money(obs.walmart_cash)}")
            parts.append(f"size {obs.raw_size_text!r}")
            if obs.sold_by:
                parts.append(f"sold by {obs.sold_by[:40]!r}")
            detail = ", ".join(parts)
        size = f"{opt.size.normalize():f}"
        typer.echo(f"  [{item.id:>3}] {obs.store:7} {item.name[:28]:28} {size:>6}  {detail}")
        if obs.parse_warnings:
            for w in json.loads(obs.parse_warnings):
                typer.secho(f"{'':16}! {w}", fg=typer.colors.YELLOW)


@app.command()
def run(
    store: Optional[str] = typer.Option(None, "--store", help="amazon or walmart (default: both)"),
    headless: bool = typer.Option(False, "--headless", help="Experimental: more likely to trigger bot checks"),
    items: Optional[str] = typer.Option(None, "--items", help="Item IDs, e.g. 3,7 (default: all active)"),
    save_html: bool = typer.Option(False, "--save-html", help="Save every product page's HTML to data/debug/<run>/pages"),
    trigger: str = typer.Option("manual", "--trigger", hidden=True),
    walmart_file: Optional[Path] = typer.Option(
        None, "--walmart-file", help="Take Walmart prices from this exported Walmart List file instead of the browser"),
    db: Path = DbOpt,
    config: Path = typer.Option(DEFAULT_CONFIG_PATH, "--config"),
):
    """Run a price check at both stores (or one)."""
    from arbiter.pricecheck import STORES, run_price_check
    from arbiter.runlock import AlreadyRunning, RunLock
    from arbiter.stores.base import load_selectors

    if store is not None and store not in STORES:
        _fail("--store must be amazon or walmart")
    stores = [store] if store else list(STORES)
    walmart_list = None
    if walmart_file is not None:
        from arbiter.stores.base import ParseError
        from arbiter.stores.walmart_file import parse_walmart_list_file

        if "walmart" not in stores:
            _fail("--walmart-file needs Walmart in the run (leave out --store, or use --store walmart)")
        try:
            walmart_list = parse_walmart_list_file(
                walmart_file.read_text(encoding="utf-8-sig"), walmart_file.name)
        except (OSError, UnicodeDecodeError, ParseError) as e:
            _fail(f"Walmart list file: {e}")
    settings = load_settings(config)
    sel = load_selectors()
    ids = _parse_ids(items)

    def echo(rec):
        ev = rec["event"]
        if ev == "item_read":
            typer.echo(f"  {rec['store']:7} item {rec['item_id']:>3}: " + ("read" if rec["available"] else "not available"))
        elif ev == "item_failed":
            typer.secho(f"  {rec['store']:7} item {rec['item_id']:>3}: attempt {rec['attempt']} failed: {rec['error']}", fg=typer.colors.YELLOW)
        elif ev in ("store_started", "store_finished", "store_blocked", "store_signed_out", "store_location"):
            typer.echo(f"{ev.replace('_', ' ')}: " + ", ".join(f"{k}={v}" for k, v in rec.items() if k not in ("ts", "event")))

    try:
        with RunLock():
            if Path(db).exists():
                from arbiter.backup import backup_before_run
                try:
                    typer.echo(f"Backed up the database to {backup_before_run(db)}")
                except Exception as e:  # a run only adds prices, so go ahead without the backup
                    typer.secho(f"Backup failed, running anyway: {e}", fg=typer.colors.YELLOW)
            with open_session(db) as s:
                result = run_price_check(
                    s, settings, sel, stores=stores, item_ids=ids, trigger=trigger,
                    headless=headless or None, save_html=save_html, echo=echo,
                    walmart_list=walmart_list, walmart_source=walmart_file.name if walmart_file else None,
                )
                typer.echo(f"\nRun {result.run_id}: {result.status}")
                if result.error_summary:
                    typer.secho(f"  {result.error_summary}", fg=typer.colors.YELLOW)
                _print_run_table(s, result.run_id)
    except AlreadyRunning as e:
        _fail(str(e))
    status = result.status
    if trigger == "schedule" and any(r.status == "blocked" and r.store == "amazon" for r in result.stores):
        status = _scheduled_retry(result.run_id, settings, sel, db, headless, echo) or status
    _run_toasts(result, settings, db, trigger, stores)
    if status not in ("completed",):
        raise typer.Exit(2)


def _scheduled_retry(run_id: int, settings, sel, db: Path, headless: bool, echo) -> str | None:
    """A scheduled run blocked at Amazon tries the blocked listings once more, schedule.blocked_retry_min later."""
    import time

    from arbiter.db.models import Run
    from arbiter.pricecheck import RUN_TIMEOUT_SEC, retry_blocked
    from arbiter.runlock import AlreadyRunning, RunLock
    from arbiter.runlog import RunLog

    log = RunLog(DATA_DIR_DEFAULT / "logs" / f"run-{run_id}.jsonl")
    with open_session(db) as s:
        first = s.get(Run, run_id)
        took = ((first.finished_at - first.started_at).total_seconds()
                if first is not None and first.finished_at and first.started_at else 0)
    wait = settings.schedule.blocked_retry_min
    log.event("retry_scheduled", store="amazon", minutes=wait)
    typer.echo(f"Amazon was blocked; trying the blocked items once more in {wait} minutes.")
    time.sleep(wait * 60)
    try:
        with RunLock(what="price check retry"):
            with open_session(db) as s:
                res = retry_blocked(s, settings, sel, run_id, "amazon", headless=headless or None, echo=echo,
                                    time_left_sec=max(RUN_TIMEOUT_SEC - took, 60))
                run = s.get(Run, run_id)
                typer.echo(f"\nRun {run_id} after the retry: {run.status}")
                if run.error_summary:
                    typer.secho(f"  {run.error_summary}", fg=typer.colors.YELLOW)
                return run.status if res is not None else None
    except AlreadyRunning:
        log.event("retry_skipped", store="amazon", reason="another run was using the browser profile")
        typer.secho("Retry skipped: another run is using the browser profile.", fg=typer.colors.YELLOW)
        return None


def _run_toasts(result, settings, db: Path, trigger: str, stores: list[str]) -> None:
    """Signed-out reminder for any run; for a scheduled Amazon-only run, "Amazon prices ready" (or
    "Review ready" when the Walmart export was added during the blocked retry's wait)."""
    from sqlalchemy import func, select

    from arbiter.attach import stores_read
    from arbiter.db.models import Evaluation, Observation
    from arbiter.notify import amazon_ready_text, review_ready_text, review_url, signed_out_text, toast
    from arbiter.pricecheck import blocked_count

    url = review_url(settings)
    with open_session(db) as s:
        signed_out = sorted({o for (o,) in s.execute(
            select(Observation.store).where(Observation.run_id == result.run_id,
                                            Observation.parse_warnings == json.dumps(["signed out"])))})
        if signed_out:
            toast(*signed_out_text(signed_out), url)
        if trigger != "schedule" or "walmart" in stores:
            return
        if "walmart" in stores_read(s, result.run_id):
            tiers = dict(s.execute(select(Evaluation.cross_tier, func.count())
                                   .where(Evaluation.run_id == result.run_id).group_by(Evaluation.cross_tier)).all())
            toast(*review_ready_text(tiers.get("strong_buy", 0), tiers.get("buy", 0)), url)
        elif "amazon" in stores_read(s, result.run_id) and "amazon" not in signed_out:
            toast(*amazon_ready_text(blocked_count(s, result.run_id, "amazon")), url)


@app.command("attach-walmart")
def attach_walmart_cmd(
    file: Path = typer.Argument(..., exists=True, dir_okay=False, help="The exported Walmart-List-*.tsv"),
    run_id: Optional[int] = typer.Option(None, "--run", help="Default: today's latest run waiting for Walmart"),
    db: Path = DbOpt,
    config: Path = typer.Option(DEFAULT_CONFIG_PATH, "--config"),
    data_dir: Path = typer.Option(DATA_DIR_DEFAULT, "--data-dir", hidden=True),
):
    """Add an exported Walmart List to a run that read Amazon but not Walmart (no browser, no new run)."""
    from arbiter.attach import AttachError, attach_walmart, waiting_run
    from arbiter.notify import review_ready_text, review_url, toast

    settings = load_settings(config)
    try:
        text = file.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as e:
        _fail(f"Walmart list file: {e}")
    with open_session(db) as s:
        if run_id is None:
            run = waiting_run(s)
            if run is None:
                _fail("No run started today is waiting for Walmart (one that read Amazon but not Walmart). "
                      "Use --run, or `arbiter run --walmart-file` for a fresh run.")
            run_id = run.id
        try:
            res = attach_walmart(s, settings, run_id, text, file.name, data_dir)
        except AttachError as e:
            _fail(f"Not added: {e}")
        w = res.walmart
        typer.echo(f"Added {file.name} to run {run_id}: {w.read} read, {w.unavailable} not available, "
                   f"{w.failed} not on the list. Copy kept as {res.saved}")
        for m in res.warnings:
            typer.secho(f"  {m}", fg=typer.colors.YELLOW)
        typer.echo(f"Review ready: {res.strong_buys} Strong Buys, {res.buys} Buys")
    toast(*review_ready_text(res.strong_buys, res.buys), review_url(settings))


@app.command("attach-export")
def attach_export_cmd(
    file: Path = typer.Argument(..., exists=True, dir_okay=False, help="An exported Amazon-List-*.tsv or Walmart-List-*.tsv"),
    run_id: Optional[int] = typer.Option(None, "--run", help="Default: today's latest run waiting for this store; "
                                                              "with none, the export starts a new run"),
    db: Path = DbOpt,
    config: Path = typer.Option(DEFAULT_CONFIG_PATH, "--config"),
    data_dir: Path = typer.Option(DATA_DIR_DEFAULT, "--data-dir", hidden=True),
):
    """Add a list export (either store) to a run that has the other store's prices, or start a run with it."""
    from arbiter.attach import AttachError, add_export, export_store
    from arbiter.notify import review_ready_text, review_url, toast

    settings = load_settings(config)
    try:
        text = file.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as e:
        _fail(f"List file: {e}")
    store = export_store(file.name, text)
    with open_session(db) as s:
        try:
            res, started = add_export(s, settings, text, file.name, data_dir, run_id)
        except AttachError as e:
            _fail(f"Not added: {e}")
        if started:
            typer.echo(f"Started run {res.run_id} with {store.title()} prices from {file.name}; "
                       f"it waits for your {'Walmart' if store == 'amazon' else 'Amazon'} export.")
        run_id = None if started else res.run_id
        w = res.walmart
        typer.echo(f"{store.title()} from {file.name} in run {res.run_id}: {w.read} read, {w.unavailable} not available, "
                   f"{w.failed} not on the list. Copy kept as {res.saved}")
        for m in res.warnings:
            typer.secho(f"  {m}", fg=typer.colors.YELLOW)
        if run_id is not None:
            typer.echo(f"Review ready: {res.strong_buys} Strong Buys, {res.buys} Buys")
    if run_id is not None:
        toast(*review_ready_text(res.strong_buys, res.buys), review_url(settings))


@app.command("copy-walmart")
def copy_walmart_cmd(
    from_run: int = typer.Option(..., "--from", help="The run whose Walmart prices are copied"),
    run_id: int = typer.Option(..., "--run", help="The run that read Amazon but has no Walmart prices"),
    db: Path = DbOpt,
    config: Path = typer.Option(DEFAULT_CONFIG_PATH, "--config"),
    data_dir: Path = typer.Option(DATA_DIR_DEFAULT, "--data-dir", hidden=True),
):
    """Copy another run's Walmart prices into a run that read Amazon but not Walmart (nothing is read again)."""
    from arbiter.attach import AttachError, copy_walmart

    settings = load_settings(config)
    with open_session(db) as s:
        try:
            res = copy_walmart(s, settings, run_id, from_run, data_dir)
        except AttachError as e:
            _fail(f"Not copied: {e}")
        w = res.walmart
        typer.echo(f"Copied Walmart prices from run {from_run} to run {run_id}: {w.read} available, "
                   f"{w.unavailable} not available")
        typer.echo(f"Review ready: {res.strong_buys} Strong Buys, {res.buys} Buys")


@app.command()
def evaluate(
    run_id: Optional[int] = typer.Option(None, "--run", help="One run (default: every finished run not yet evaluated)"),
    all_runs: bool = typer.Option(False, "--all", help="Recompute every finished run, oldest first"),
    db: Path = DbOpt,
    config: Path = typer.Option(DEFAULT_CONFIG_PATH, "--config"),
):
    """Compute winners, edges and tiers from saved observations (no browser)."""
    from arbiter.evaluate import evaluate_run, evaluate_runs

    settings = load_settings(config)
    with open_session(db) as s:
        if run_id is not None:
            try:
                rows = evaluate_run(s, run_id, settings)
            except LookupError as e:
                _fail(str(e))
            typer.echo(f"Run {run_id}: {len(rows)} item(s) evaluated")
            return
        done = evaluate_runs(s, settings, only_missing=not all_runs)
    typer.echo(f"Evaluated run(s): {', '.join(map(str, done))}" if done else "Nothing to evaluate.")


@app.command("clean-debug")
def clean_debug_cmd(
    days: int = typer.Option(14, "--days", min=1, help="Keep debug folders newer than this many days"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Only list what would be deleted"),
    data_dir: Path = typer.Option(DATA_DIR_DEFAULT, "--data-dir", hidden=True),
):
    """Delete data/debug/<run-id>/ folders older than 14 days (also done at the start of each run)."""
    from arbiter.cleanup import clean_debug

    res = clean_debug(data_dir, days=days, dry_run=dry_run)
    verb = "Would delete" if dry_run else "Deleted"
    if res.removed:
        typer.echo(f"{verb} {len(res.removed)} debug folder(s) (runs {', '.join(f.name for f in res.removed)}), "
                   f"{res.freed_bytes / 1e6:.1f} MB")
    else:
        typer.echo(f"No debug folders older than {days} days.")
    for m in res.failed:
        typer.secho(f"  Could not delete {m}", fg=typer.colors.YELLOW)


@app.command()
def carts(
    run_id: int = typer.Option(..., "--run", help="The run whose saved plan to add"),
    store: Optional[str] = typer.Option(None, "--store", help="amazon or walmart (default: both)"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Same as the default: show the plan and URLs, add nothing"),
    use_browser: bool = typer.Option(False, "--browser",
                                     help="Test only: try the adds in the automated Edge (Walmart refuses it)"),
    headless: bool = typer.Option(False, "--headless", help="Experimental: more likely to trigger bot checks"),
    db: Path = DbOpt,
    config: Path = typer.Option(DEFAULT_CONFIG_PATH, "--config"),
    data_dir: Path = typer.Option(DATA_DIR_DEFAULT, "--data-dir", hidden=True),
):
    """Show a run's approved plan and the cart-add URLs to open in your own browser.

    The app does not fill the carts itself (decided 2026-12-08): open each URL, then mark the
    items added on the cart results page."""
    from arbiter.carts import cart_urls, pending, plan_rows, run_cart_step
    from arbiter.db.models import Run
    from arbiter.runlock import AlreadyRunning, RunLock
    from arbiter.runlog import RunLog
    from arbiter.stores.base import load_selectors

    if store is not None and store not in ("amazon", "walmart"):
        _fail("--store must be amazon or walmart")
    stores = [store] if store else ["walmart", "amazon"]
    settings = load_settings(config)
    sel = load_selectors()
    with open_session(db) as s:
        run = s.get(Run, run_id)
        if run is None:
            _fail(f"no run with id {run_id}")
        if not plan_rows(s, run_id):
            _fail(f"Run {run_id} has no saved plan: approve items on the review screen first.")
        pend = pending(s, run_id)
        urls = cart_urls(pend, sel)
        for st in stores:
            typer.echo(f"{st.title()}: {len(pend[st])} line(s) to add")
            for p in pend[st]:
                typer.echo(f"  {p.name[:40]:40} {p.label:22} qty {p.qty}")
            if urls[st]:
                typer.echo(f"  URL: {urls[st]}")
        if dry_run or not use_browser:
            run_cart_step(s, run, settings, sel, stores=stores, dry_run=True,
                          log=RunLog(data_dir / "logs" / f"run-{run_id}.jsonl"))
            typer.echo("Nothing was added. Open each URL in your own browser, then mark the items added "
                       f"on the cart results page (/runs/{run_id}/carts).")
            return
        if not any(pend[st] for st in stores):
            typer.echo("Everything in the plan is already in the carts.")
            return
        typer.echo("Opening Edge to add the items…")
        try:
            with RunLock(what="cart step"):
                results = run_cart_step(s, run, settings, sel, stores=stores, headless=headless or None,
                                        log=RunLog(data_dir / "logs" / f"run-{run_id}.jsonl"),
                                        debug_dir=data_dir / "debug" / str(run_id))
        except AlreadyRunning as e:
            _fail(str(e))
    failed = False
    with open_session(db) as s:
        still = cart_urls(pending(s, run_id), sel)
    for r in results:
        if r.status == "nothing":
            continue
        line = f"{r.store.title()}: {r.status}" + (f" ({r.message})" if r.message else "")
        if r.subtotal is not None:
            line += f", cart subtotal ${r.subtotal:.2f}"
        typer.echo(line)
        if r.status not in ("added",):
            failed = True
            if still.get(r.store):
                # Only what is not in the cart yet: the URLs add blindly.
                typer.echo(f"  Open this URL once in your own browser to add the rest: {still[r.store]}")
    if failed:
        raise typer.Exit(2)


@app.command("fetch-item", hidden=True)
def fetch_item_cmd(
    amazon: str = typer.Option(..., "--amazon"),
    walmart: str = typer.Option("", "--walmart"),
    out: Path = typer.Option(..., "--out"),
    config: Path = typer.Option(DEFAULT_CONFIG_PATH, "--config"),
):
    """Read one new item at both stores for the Add form (used by the web app)."""
    from arbiter.fetchitem import fetch_item
    from arbiter.runlock import AlreadyRunning, RunLock
    from arbiter.stores.base import load_selectors

    try:
        asin = catalog.extract_asin(amazon)
        wid = catalog.extract_walmart_id(walmart) if walmart.strip() else ""
    except ValueError as e:
        _fail(str(e))
    settings = load_settings(config)
    try:
        with RunLock(what="item fetch"):
            result = fetch_item(settings, load_selectors(), asin, wid)
    except AlreadyRunning as e:
        _fail(str(e))
    tmp = out.with_suffix(".tmp")
    tmp.write_text(json.dumps(result.to_dict()), encoding="utf-8")
    tmp.replace(out)


@app.command()
def serve(
    port: Optional[int] = typer.Option(None, "--port", help="Default: web.port in config.yaml (8765)"),
    db: Path = DbOpt,
    config: Path = typer.Option(DEFAULT_CONFIG_PATH, "--config"),
):
    """Start the local web app (bound to this computer only)."""
    import uvicorn

    from arbiter.web.app import LOOPBACK, create_app

    settings = load_settings(config)
    if settings.web.host not in LOOPBACK:
        _fail(f"web.host must be 127.0.0.1 or localhost, not {settings.web.host!r}")
    port = port or settings.web.port
    from arbiter.exports import export_folder
    from arbiter.serverctl import PortInUse, take_over_port

    host = "127.0.0.1" if settings.web.host == "localhost" else settings.web.host
    try:
        note = take_over_port(host, port)
    except PortInUse as e:
        _fail(f"Not started: {e}")
    if note:
        typer.echo(note)
    typer.echo(f"Arbiter web app: http://{settings.web.host}:{port}")
    typer.echo(f"Watching {export_folder(settings)} for Walmart-List-*.tsv exports")
    uvicorn.run(create_app(db, config, watch_exports=True), host=settings.web.host, port=port, log_level="warning")


schedule_app = typer.Typer(help="Windows scheduled tasks (daily price check, web app at logon)",
                            no_args_is_help=True)
app.add_typer(schedule_app, name="schedule")


@schedule_app.command("install")
def schedule_install(
    dry_run: bool = typer.Option(False, "--dry-run", help="Show the commands and task files; change nothing"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation"),
    config: Path = typer.Option(DEFAULT_CONFIG_PATH, "--config"),
):
    """Create (or replace) the "Arbiter price check" and "Arbiter web app" scheduled tasks."""
    from arbiter import scheduler

    settings = load_settings(config)
    plan = scheduler.install_plan(settings)
    for task in plan:
        typer.echo(f"{task.name}: {task.summary}")
        typer.echo(f"  task file: {task.xml_path}")
        typer.echo(f"  > {scheduler.show(task.create_cmd())}")
    if dry_run:
        scheduler.write_xml(plan)
        typer.echo("\nDry run: task files written, no task was created.")
        return
    if not yes:
        typer.confirm("Create these scheduled tasks?", abort=True)
    scheduler.write_xml(plan)
    try:
        for task in plan:
            typer.echo(scheduler.run_schtasks(task.create_cmd()))
    except scheduler.SchtasksError as e:
        _fail(str(e))
    typer.echo("Installed. The web app starts at your next logon; start it now with `arbiter serve` if it is not running.")


@schedule_app.command("remove")
def schedule_remove(yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation")):
    """Delete the Arbiter scheduled tasks."""
    from arbiter import scheduler

    for name in scheduler.TASK_NAMES:
        typer.echo(f"  > {scheduler.show(scheduler.delete_cmd(name))}")
    if not yes:
        typer.confirm("Delete these scheduled tasks?", abort=True)
    for name in scheduler.TASK_NAMES:
        try:
            typer.echo(scheduler.run_schtasks(scheduler.delete_cmd(name)))
        except scheduler.SchtasksError as e:
            typer.secho(str(e), fg=typer.colors.YELLOW)


def _set_amazon_read(config: Path, on: bool) -> None:
    from arbiter import scheduler
    from arbiter.settings_file import write_settings

    settings = load_settings(config)
    new = settings.model_copy(update={"schedule": settings.schedule.model_copy(update={"amazon_read": on})})
    write_settings(config, new)
    typer.echo(f"config.yaml: schedule.amazon_read = {'true' if on else 'false'}")
    try:
        typer.echo(scheduler.run_schtasks(scheduler.change_cmd(scheduler.PRICE_CHECK, enable=on)))
    except scheduler.SchtasksError as e:
        typer.secho(f"{e} (is the task installed? `arbiter schedule install`)", fg=typer.colors.YELLOW)


@schedule_app.command("pause")
def schedule_pause(config: Path = typer.Option(DEFAULT_CONFIG_PATH, "--config")):
    """Turn off the daily automated Amazon read (schedule.amazon_read; the task stays installed)."""
    _set_amazon_read(config, False)
    typer.echo("The daily Amazon read is paused. Export your Amazon and Walmart Lists with the bookmarklets instead.")


@schedule_app.command("resume")
def schedule_resume(config: Path = typer.Option(DEFAULT_CONFIG_PATH, "--config")):
    """Turn the daily automated Amazon read back on."""
    _set_amazon_read(config, True)


slots_app = typer.Typer(help="Amazon same-day delivery slots: the timed check and its timeline",
                         no_args_is_help=True)
app.add_typer(slots_app, name="slots")


@slots_app.command("check")
def slots_check(
    db: Path = DbOpt,
    config: Path = typer.Option(DEFAULT_CONFIG_PATH, "--config"),
    data_dir: Path = typer.Option(DATA_DIR_DEFAULT, "--data-dir", hidden=True),
):
    """Load one Amazon grocery product page and record whether same-day slots are open (opens Edge)."""
    from arbiter.runlock import AlreadyRunning, RunLock
    from arbiter.slots import STATE_LABELS, check_slots
    from arbiter.stores.base import load_selectors

    settings = load_settings(config)
    if not settings.slots.enabled:
        typer.echo("The slot check is turned off (slots.enabled).")
        return
    try:
        with RunLock(what="slot check"):
            with open_session(db) as s:
                res = check_slots(s, settings, load_selectors(), data_dir)
    except AlreadyRunning as e:
        typer.echo(f"Skipped: {e}")
        return
    if res.check is None:
        typer.echo(f"Skipped: {res.skipped}")
        return
    c = res.check
    typer.echo(f"{STATE_LABELS[c.state]} ({c.asin}): {c.detail or '-'}")
    if settings.slots.notify:
        from arbiter.notify import review_url, toast
        from arbiter.slots import previous_slot_state, toast_text

        with open_session(db) as s:
            text = toast_text(c, previous_slot_state(s, c))
        if text:
            toast(*text, review_url(settings) + "slots")


@app.command("export-amazon")
def export_amazon_cmd(
    out_dir: Optional[Path] = typer.Option(None, "--out-dir", help="Folder to save the TSV (default: Downloads / walmart.export_dir)"),
    config: Path = typer.Option(DEFAULT_CONFIG_PATH, "--config"),
    data_dir: Path = typer.Option(DATA_DIR_DEFAULT, "--data-dir", hidden=True),
):
    """Export the Amazon Arbiter List to a TSV file in the Downloads folder (opens Edge)."""
    from arbiter.amazon_export import OK, SIGNED_OUT, export_amazon_list
    from arbiter.runlock import AlreadyRunning, RunLock
    from arbiter.stores.base import load_selectors

    settings = load_settings(config)
    if not settings.amazon.list_url:
        _fail("amazon.list_url is not set in config.yaml")
    try:
        with RunLock(what="amazon list export"):
            res = export_amazon_list(settings, load_selectors(), data_dir, out_dir=out_dir)
    except AlreadyRunning as e:
        typer.echo(f"Skipped: {e}")
        return
    if res.status == OK:
        typer.echo(
            f"Exported {res.item_count} item(s) to {res.path} "
            f"(missing price: {res.missing_price}, delivery charge: {res.with_fee}, unavailable: {res.unavailable})"
        )
        return
    typer.secho(f"Amazon export {res.status}: {res.detail}", fg=typer.colors.YELLOW, err=True)
    if res.status == SIGNED_OUT:
        from arbiter.notify import review_url, signed_out_text, toast

        toast(*signed_out_text(["amazon"]), review_url(settings))
    raise typer.Exit(2)


@app.command("export-walmart")
def export_walmart_cmd(
    out_dir: Optional[Path] = typer.Option(None, "--out-dir", help="Folder to save the TSV (default: Downloads / walmart.export_dir)"),
    page: Optional[int] = typer.Option(None, "--page", min=1, help="Read a specific page number instead of the next missing page"),
    reset: bool = typer.Option(False, "--reset", help="Discard today's staged pages and start from page 1"),
    config: Path = typer.Option(DEFAULT_CONFIG_PATH, "--config"),
    data_dir: Path = typer.Option(DATA_DIR_DEFAULT, "--data-dir", hidden=True),
):
    """Read one page of the Walmart List into today's staged export; writes the TSV once all pages are collected (opens Edge)."""
    from arbiter.runlock import AlreadyRunning, RunLock
    from arbiter.stores.base import load_selectors
    from arbiter.walmart_export import ALREADY_DONE, OK, SIGNED_OUT, STAGED, export_walmart_step

    settings = load_settings(config)
    if not settings.walmart.list_url:
        _fail("walmart.list_url is not set in config.yaml")
    try:
        with RunLock(what="walmart list export"):
            res = export_walmart_step(
                settings, load_selectors(), data_dir,
                out_dir=out_dir, page_num=page, reset=reset,
            )
    except AlreadyRunning as e:
        typer.echo(f"Skipped: {e}")
        return
    if res.status == ALREADY_DONE:
        typer.echo(f"Walmart export already complete for today ({res.item_count} item(s) at {res.path}).")
        return
    if res.status == STAGED:
        typer.echo(
            f"Staged Walmart page {res.page_read}/{res.total_pages} "
            f"({res.pages_done}/{res.total_pages} pages, {res.item_count} item(s) so far)."
        )
        return
    if res.status == OK:
        typer.echo(
            f"Exported {res.item_count} item(s) across {res.total_pages} page(s) to {res.path} "
            f"(missing price: {res.missing_price}, out of stock: {res.out_of_stock}, Walmart Cash: {res.walmart_cash_count})"
        )
        return
    typer.secho(f"Walmart export {res.status} (page {res.page_read}): {res.detail}", fg=typer.colors.YELLOW, err=True)
    if res.status == SIGNED_OUT:
        from arbiter.notify import review_url, signed_out_text, toast

        toast(*signed_out_text(["walmart"]), review_url(settings))
    raise typer.Exit(2)


@slots_app.command("show")
def slots_show(days: int = typer.Option(7, "--days"), db: Path = DbOpt):
    """The recorded slot states, one line per day (local times)."""
    from arbiter.review import local
    from arbiter.slots import timeline

    with open_session(db) as s:
        rows = timeline(s, days=days)
    if not rows:
        typer.echo("No slot checks yet.")
        return
    by_day: dict = {}
    for c in rows:
        t = local(c.checked_at)
        suffix = "*" if c.source == "export" else (f" ({c.asin})" if c.asin else "")
        by_day.setdefault(t.date(), []).append(f"{t:%H:%M} {c.state}{suffix}")
    for day, marks in by_day.items():
        typer.echo(f"{day:%a %m-%d}: " + ", ".join(marks))
    typer.echo("(* from a list export)")


mcp_app = typer.Typer(help="MCP server dual-auth and OAuth management", no_args_is_help=True)
app.add_typer(mcp_app, name="mcp")


@mcp_app.command("mint-token")
def mcp_mint_token(
    no_clipboard: bool = typer.Option(False, "--no-clipboard", help="Do not copy the token to the clipboard"),
):
    """Generate a new static MCP bearer token, store its scrypt hash in Windows Credential Manager, and copy the token to the clipboard."""
    import subprocess

    from arbiter.mcp_auth import DEFAULT_CREDENTIAL_TARGET, mint_static_token

    token = mint_static_token(DEFAULT_CREDENTIAL_TARGET)
    if not no_clipboard:
        try:
            subprocess.run(["clip.exe"], input=token.encode("utf-8"), check=True)
            typer.echo(
                f"Stored new scrypt hash in Windows Credential Manager ({DEFAULT_CREDENTIAL_TARGET}) "
                "and copied the raw bearer token to your clipboard."
            )
            typer.echo("Paste it into your password manager, clear your clipboard, and restart the web app.")
            return
        except Exception as e:
            _fail(f"Stored hash in Credential Manager, but failed to copy token to clipboard: {e}")
    typer.echo(
        f"Stored new scrypt hash in Windows Credential Manager ({DEFAULT_CREDENTIAL_TARGET}). "
        "Restart the web app for it to take effect."
    )


@mcp_app.command("revoke-oauth")
def mcp_revoke_oauth(data_dir: Path = typer.Option(DATA_DIR_DEFAULT, "--data-dir", hidden=True)):
    """Revoke ALL OAuth 2.1 grants (deletes signing key and token store; static bearer token is unaffected)."""
    from arbiter.mcp_oauth import revoke_all_oauth

    removed = revoke_all_oauth(data_dir)
    if not removed:
        typer.echo("No OAuth key or store files found.")
        return
    for p in removed:
        typer.echo(f"Removed {p}")
    typer.echo("Restart the web app (`Arbiter web app` task) to invalidate all outstanding OAuth access tokens.")


@mcp_app.command("status")
def mcp_status(data_dir: Path = typer.Option(DATA_DIR_DEFAULT, "--data-dir", hidden=True)):
    """Show MCP auth configuration status (never prints secrets)."""
    from arbiter.mcp_auth import DEFAULT_CREDENTIAL_TARGET, load_static_token_hash
    from arbiter.mcp_oauth import load_public_url

    has_static = False
    try:
        has_static = load_static_token_hash(DEFAULT_CREDENTIAL_TARGET) is not None
    except ValueError as e:
        typer.secho(f"Static bearer hash invalid: {e}", fg=typer.colors.RED)
    typer.echo(f"Static bearer ({DEFAULT_CREDENTIAL_TARGET}): {'configured' if has_static else 'not configured'}")
    public_url = load_public_url(data_dir)
    typer.echo(f"OAuth 2.1 (data/public_url.txt): {'enabled' if public_url else 'disabled'}")
    store_path = Path(data_dir) / "oauth_store.json"
    if store_path.is_file():
        data = json.loads(store_path.read_text(encoding="utf-8"))
        typer.echo(
            f"OAuth store: {len(data.get('clients', {}))} DCR client(s), "
            f"{len(data.get('refresh_tokens', {}))} refresh token(s), "
            f"{len(data.get('revoked_families', []))} revoked family/families"
        )


def _windowless_output() -> None:
    """Under pythonw (the scheduled tasks) there is no console: send output to data/logs/task-<command>.out."""
    import sys
    from datetime import datetime

    if sys.stdout is not None and sys.stderr is not None:
        return
    cmd = next((a for a in sys.argv[1:] if not a.startswith("-")), "arbiter")
    out = DATA_DIR_DEFAULT / "logs" / f"task-{cmd}.out"
    out.parent.mkdir(parents=True, exist_ok=True)
    fh = open(out, "a", encoding="utf-8", buffering=1)
    fh.write(f"\n==== {datetime.now():%Y-%m-%d %H:%M:%S} arbiter {' '.join(sys.argv[1:])}\n")
    sys.stdout = sys.stderr = fh


if __name__ == "__main__":
    _windowless_output()
    app()
