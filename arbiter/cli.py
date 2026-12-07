"""`arbiter` command line (Typer). Phase 1: database and item catalog commands."""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Optional

import typer
from pydantic import ValidationError

from arbiter import items as catalog
from arbiter.config import DEFAULT_DB_PATH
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


if __name__ == "__main__":
    app()
