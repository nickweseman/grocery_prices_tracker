"""`arbiter` command line (Typer)."""
from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Optional

import typer
from pydantic import ValidationError

from arbiter import items as catalog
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


@items_app.command("list")
def items_list(
    db: Path = DbOpt,
    active_only: bool = typer.Option(False, "--active-only"),
    search: Optional[str] = typer.Option(None, "--search", "-s"),
):
    """List items."""
    with open_session(db) as s:
        rows = catalog.list_items(s, include_inactive=not active_only, search=search)
        if not rows:
            typer.echo("No items.")
            return
        typer.echo(f"{'ID':>4}  {'ACT':3}  {'ASIN':10}  {'WALMART':>12}  {'AMZ SIZE':>9}  {'WMT SIZE':>9}  {'UNIT':5}  {'QTY':>3}  NAME")
        for it in rows:
            typer.echo(
                f"{it.id:>4}  {'yes' if it.active else 'no':3}  {it.amazon_asin:10}  {it.walmart_item_id:>12}  "
                f"{it.amazon_size:>9}  {it.walmart_size:>9}  {it.size_unit:5}  {it.default_qty:>3}  {it.name}"
            )


@items_app.command("show")
def items_show(item_id: int, db: Path = DbOpt):
    """Show one item."""
    with open_session(db) as s:
        try:
            it = catalog.get_item(s, item_id)
        except LookupError as e:
            _fail(str(e))
        for c in catalog.CSV_COLUMNS:
            typer.echo(f"{c:16} {getattr(it, c)}")


@items_app.command("add")
def items_add(
    name: str = typer.Option(..., "--name"),
    amazon: str = typer.Option(..., "--amazon", help="Amazon ASIN or product URL"),
    walmart: str = typer.Option(..., "--walmart", help="Walmart item ID or product URL"),
    amazon_size: Decimal = typer.Option(..., "--amazon-size", parser=Decimal),
    walmart_size: Decimal = typer.Option(..., "--walmart-size", parser=Decimal),
    unit: str = typer.Option(..., "--unit", help="oz, fl_oz or count"),
    category: Optional[str] = typer.Option(None, "--category"),
    qty: int = typer.Option(1, "--qty"),
    notes: Optional[str] = typer.Option(None, "--notes"),
    db: Path = DbOpt,
):
    """Add an item pair (sizes in base units: oz, fl_oz or total count)."""
    try:
        data = catalog.ItemIn(
            name=name, amazon_asin=amazon, walmart_item_id=walmart, amazon_size=amazon_size,
            walmart_size=walmart_size, size_unit=unit, category=category, default_qty=qty, notes=notes,
        )
    except ValidationError as e:
        _fail(_fmt_validation(e))
    with open_session(db) as s:
        try:
            it = catalog.add_item(s, data)
        except ValueError as e:
            _fail(str(e))
        typer.echo(f"Added item {it.id}: {it.name}")


@items_app.command("edit")
def items_edit(
    item_id: int,
    name: Optional[str] = typer.Option(None, "--name"),
    amazon: Optional[str] = typer.Option(None, "--amazon"),
    walmart: Optional[str] = typer.Option(None, "--walmart"),
    amazon_size: Optional[Decimal] = typer.Option(None, "--amazon-size", parser=Decimal),
    walmart_size: Optional[Decimal] = typer.Option(None, "--walmart-size", parser=Decimal),
    unit: Optional[str] = typer.Option(None, "--unit"),
    category: Optional[str] = typer.Option(None, "--category"),
    qty: Optional[int] = typer.Option(None, "--qty"),
    notes: Optional[str] = typer.Option(None, "--notes"),
    db: Path = DbOpt,
):
    """Change fields of an item."""
    with open_session(db) as s:
        try:
            it = catalog.update_item(
                s, item_id, name=name, amazon_asin=amazon, walmart_item_id=walmart,
                amazon_size=amazon_size, walmart_size=walmart_size, size_unit=unit,
                category=category, default_qty=qty, notes=notes,
            )
        except ValidationError as e:
            _fail(_fmt_validation(e))
        except (LookupError, ValueError) as e:
            _fail(str(e))
        typer.echo(f"Updated item {it.id}: {it.name}")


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
            it = catalog.get_item(s, item_id)
        except LookupError as e:
            _fail(str(e))
        if not yes:
            typer.confirm(f"Delete item {it.id} ({it.name}) and all its history?", abort=True)
        catalog.delete_item(s, item_id)
        typer.echo(f"Deleted item {item_id}")


@items_app.command("import")
def items_import(file: Path = typer.Argument(..., exists=True, dir_okay=False), db: Path = DbOpt):
    """Import items from a CSV with the same columns as the items table."""
    with open_session(db) as s:
        res = catalog.import_csv_file(s, file)
    if not res.ok:
        typer.secho("Import failed; nothing was saved:", fg=typer.colors.RED, err=True)
        for e in res.errors:
            typer.secho(f"  {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)
    typer.echo(f"Imported {res.added} new, {res.updated} updated.")


@items_app.command("export")
def items_export(
    file: Optional[Path] = typer.Argument(None, help="Output file (stdout if omitted)"),
    db: Path = DbOpt,
):
    """Export all items as CSV."""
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
    from arbiter.db.models import Item, Observation

    rows = s.execute(
        sa_select(Observation, Item).join(Item, Item.id == Observation.item_id)
        .where(Observation.run_id == run_id).order_by(Item.id, Observation.store)
    ).all()
    for obs, item in rows:
        if not obs.available:
            detail = "not available"
        else:
            parts = [f"price {_money(obs.list_price)}"]
            if obs.sns_price is not None:
                parts.append(f"S&S {_money(obs.sns_price)}")
            if obs.coupon_type == "pct":
                parts.append(f"coupon {obs.coupon_value * 100:g}%" + (" (also S&S)" if obs.coupon_applies_to_sns else ""))
            elif obs.coupon_type == "amount":
                parts.append(f"coupon {_money(obs.coupon_value)}" + (" (also S&S)" if obs.coupon_applies_to_sns else ""))
            if obs.walmart_cash:
                parts.append(f"Walmart Cash {_money(obs.walmart_cash)}")
            parts.append(f"size {obs.raw_size_text!r}")
            if obs.sold_by:
                parts.append(f"sold by {obs.sold_by[:40]!r}")
            detail = ", ".join(parts)
        typer.echo(f"  [{item.id:>3}] {obs.store:7} {item.name[:32]:32}  {detail}")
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
    if result.status not in ("completed",):
        raise typer.Exit(2)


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


@app.command("fetch-item", hidden=True)
def fetch_item_cmd(
    amazon: str = typer.Option(..., "--amazon"),
    walmart: str = typer.Option(..., "--walmart"),
    out: Path = typer.Option(..., "--out"),
    config: Path = typer.Option(DEFAULT_CONFIG_PATH, "--config"),
):
    """Read one new item at both stores for the Add form (used by the web app)."""
    from arbiter.fetchitem import fetch_item
    from arbiter.runlock import AlreadyRunning, RunLock
    from arbiter.stores.base import load_selectors

    try:
        asin, wid = catalog.extract_asin(amazon), catalog.extract_walmart_id(walmart)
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
    typer.echo(f"Arbiter web app: http://{settings.web.host}:{port}")
    uvicorn.run(create_app(db, config), host=settings.web.host, port=port, log_level="warning")


if __name__ == "__main__":
    app()
