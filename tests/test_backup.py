"""Automatic backups before each run."""
import csv
import sqlite3
from datetime import datetime, timedelta

from arbiter.backup import backup_before_run
from tests.conftest import D, add_pair


def test_backup_copies_db_and_items_csv(session, db_path):
    add_pair(session, name="Milk", amazon_asin="B00EXAMPL1", walmart_item_id="111",
             amazon_size=D(128), walmart_size=D(128), size_unit="fl_oz")
    dest = backup_before_run(db_path)
    assert dest.parent == db_path.parent / "backups" and dest.name.startswith("before-run-")
    c = sqlite3.connect(dest)
    assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert c.execute("SELECT p.name, o.store, o.listing_id FROM products p JOIN options o ON o.product_id = p.id "
                     "ORDER BY o.store").fetchall() == [("Milk", "amazon", "B00EXAMPL1"), ("Milk", "walmart", "111")]
    c.close()
    rows = list(csv.DictReader(dest.with_suffix(".csv").open(encoding="utf-8")))
    assert [(r["name"], r["store"], r["listing_id"]) for r in rows] == [("Milk", "amazon", "B00EXAMPL1"), ("Milk", "walmart", "111")]


def test_keeps_newest_and_never_touches_manual_backups(session, db_path):
    backups = db_path.parent / "backups"
    backups.mkdir()
    manual = backups / "arbiter-20261207-163437.db"
    manual.write_bytes(b"x")
    t = datetime(2026, 12, 1, 6, 0)
    for i in range(5):
        backup_before_run(db_path, keep=3, now=t + timedelta(days=i))
    left = sorted(p.name for p in backups.glob("before-run-*"))
    assert left == [f"before-run-2026120{d}-060000.{ext}" for d in (3, 4, 5) for ext in ("csv", "db")]
    assert manual.exists()
