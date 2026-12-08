import sqlite3
from decimal import Decimal

import pytest
from sqlalchemy import inspect, select

from arbiter.db import Evaluation, Observation, Option, Product, Run, make_engine, upgrade
from arbiter.items import delete_product
from tests.conftest import D, add_pair, opt

SPEC_COLUMNS = {
    "products": {"id", "name", "category", "active", "size_unit", "suggest_larger_threshold",
                 "suggest_smaller_threshold", "notes", "created_at"},
    "options": {"id", "product_id", "store", "listing_id", "size", "qty", "role", "active", "created_at"},
    "runs": {"id", "started_at", "finished_at", "trigger", "status", "error_summary"},
    "observations": {"id", "run_id", "option_id", "store", "available", "list_price", "sns_price",
                     "coupon_type", "coupon_value", "coupon_applies_to_sns", "coupon_applies_to_cart", "walmart_cash", "sold_by", "raw_size_text",
                     "scraped_at", "parse_warnings"},
    "evaluations": {"run_id", "product_id", "amazon_option_id", "walmart_option_id", "amazon_effective_unit",
                    "walmart_effective_unit", "winner", "winner_channel", "edge_pct", "cross_tier",
                    "suggest_larger_option_id", "suggest_larger_pct", "suggest_smaller_option_id", "suggest_smaller_pct",
                    "hist_percentile", "hist_tier", "hist_n"},
    "cart_plans": {"run_id", "option_id", "store", "qty", "source", "added_qty", "added_ok", "added_at", "error"},
    "ignored_warnings": {"option_id", "message", "created_at"},
}


def test_migration_creates_spec_schema(db_path):
    upgrade(db_path)
    upgrade(db_path)  # idempotent
    insp = inspect(make_engine(db_path))
    assert "items" not in insp.get_table_names()
    for table, cols in SPEC_COLUMNS.items():
        assert {c["name"] for c in insp.get_columns(table)} == cols, table


def _item(session):
    return add_pair(session, name="Milk", amazon_asin="B00EXAMPL2", walmart_item_id="10450114",
                    amazon_size=D(128), walmart_size=D(128), size_unit="fl_oz")


def test_decimals_round_trip_exactly(session):
    it = _item(session)
    run = Run(trigger="manual")
    session.add(run)
    session.flush()
    session.add(Observation(run_id=run.id, option_id=opt(it, "walmart").id, store="walmart", available=True,
                            list_price=D("3.48"), walmart_cash=D("0.10")))
    session.add(Observation(run_id=run.id, option_id=opt(it, "amazon").id, store="amazon", available=True,
                            list_price=D("3.99"), sns_price=D("3.79"), coupon_type="pct",
                            coupon_value=D("0.15"), coupon_applies_to_sns=True))
    session.add(Evaluation(run_id=run.id, product_id=it.id, walmart_effective_unit=D("2.6474"),
                           edge_pct=D("0.0412345678901234567890")))
    session.commit()
    session.expire_all()
    obs = session.scalars(select(Observation).where(Observation.store == "walmart")).one()
    assert obs.list_price == Decimal("3.48") and isinstance(obs.list_price, Decimal)
    amz = session.scalars(select(Observation).where(Observation.store == "amazon")).one()
    assert amz.coupon_applies_to_sns is True and amz.coupon_value == Decimal("0.15")
    ev = session.scalars(select(Evaluation)).one()
    assert ev.edge_pct == Decimal("0.0412345678901234567890")


def test_migration_0002_upgrades_existing_db(db_path):
    from alembic import command
    from arbiter.db.session import alembic_config
    command.upgrade(alembic_config(db_path), "0001")
    cols = {c["name"] for c in inspect(make_engine(db_path)).get_columns("observations")}
    assert "coupon_applies_to_sns" not in cols
    upgrade(db_path)
    cols = {c["name"] for c in inspect(make_engine(db_path)).get_columns("observations")}
    assert "coupon_applies_to_sns" in cols
    # an existing database behind the latest migration is backed up first
    assert list((db_path.parent / "backups").glob("before-migration-*.db"))


def test_delete_item_removes_history(session):
    it = _item(session)
    run = Run(trigger="manual")
    session.add(run)
    session.flush()
    a = opt(it, "amazon")
    session.add(Observation(run_id=run.id, option_id=a.id, store="amazon", available=False))
    session.add(Evaluation(run_id=run.id, product_id=it.id, amazon_option_id=a.id))
    session.commit()
    from arbiter.db import IgnoredWarning
    session.add(IgnoredWarning(option_id=a.id, message="size not understood: 'Bite'"))
    session.commit()
    delete_product(session, it.id)
    assert session.scalars(select(IgnoredWarning)).all() == []
    assert session.scalars(select(Observation)).all() == []
    assert session.scalars(select(Evaluation)).all() == []
    assert session.scalars(select(Option)).all() == []
    assert session.get(Product, it.id) is None
    assert session.get(Run, run.id) is not None


# ---- Phase 3.5 migration: items -> products and options ------------------------------

def _old_db(db_path):
    """A database at revision 0003 with items, two runs of observations and an ignored note."""
    from alembic import command
    from arbiter.db.session import alembic_config
    command.upgrade(alembic_config(db_path), "0003")
    c = sqlite3.connect(db_path)
    items = [  # id, name, asin, walmart id, amazon size, walmart size, unit
        (1, "Berries, 16 oz", "B0AAAAAAA1", "100", "16", "16", "oz"),
        (2, "Berries, 48 oz", "B0AAAAAAA1", "101", "16", "48", "oz"),  # shares the Amazon listing
        (3, "Milk", "B0AAAAAAA3", "300", "128", "128", "fl_oz"),
    ]
    for i, name, asin, wid, asz, wsz, unit in items:
        c.execute("INSERT INTO items (id, name, active, amazon_asin, walmart_item_id, amazon_size, walmart_size, "
                  "size_unit, default_qty, created_at) VALUES (?, ?, 1, ?, ?, ?, ?, ?, 1, '2026-12-01 00:00:00')",
                  (i, name, asin, wid, asz, wsz, unit))
    for run in (1, 2):
        c.execute("INSERT INTO runs (id, started_at, trigger, status) VALUES (?, ?, 'manual', 'completed')",
                  (run, f"2026-12-0{run} 06:00:00"))
        for i in (1, 2, 3):
            for store in ("amazon", "walmart"):
                c.execute("INSERT INTO observations (run_id, item_id, store, available, list_price, scraped_at) "
                          "VALUES (?, ?, ?, 1, ?, '2026-12-01 06:00:00')", (run, i, store, f"{i}.{run}0"))
    c.execute("INSERT INTO evaluations (run_id, item_id, winner) VALUES (1, 1, 'amazon')")
    c.execute("INSERT INTO ignored_warnings (item_id, store, message, created_at) VALUES "
              "(2, 'walmart', 'page size 40 oz differs', '2026-12-01 00:00:00'), "
              "(1, 'amazon', 'note A', '2026-12-01 00:00:00'), (2, 'amazon', 'note A', '2026-12-02 00:00:00')")
    c.commit()
    c.close()


def _groups(tmp_path, monkeypatch, text):
    f = tmp_path / "groups.csv"
    f.write_text("item_id,item_name,product,amazon_role,walmart_role,note\n" + text, encoding="utf-8")
    monkeypatch.setenv("ARBITER_PRODUCT_GROUPS", str(f))


def test_migration_groups_items_into_products(db_path, tmp_path, monkeypatch):
    _old_db(db_path)
    _groups(tmp_path, monkeypatch, "1,x,Frozen Berries,preferred,preferred,\n2,x,Frozen Berries,shared,other,\n")
    upgrade(db_path)
    c = sqlite3.connect(db_path)
    assert c.execute("SELECT id, name, size_unit FROM products ORDER BY id").fetchall() == [
        (1, "Frozen Berries", "oz"), (3, "Milk", "fl_oz")]
    assert c.execute("SELECT product_id, store, listing_id, size, role FROM options ORDER BY product_id, store, size").fetchall() == [
        (1, "amazon", "B0AAAAAAA1", "16", "preferred"), (1, "walmart", "100", "16", "preferred"),
        (1, "walmart", "101", "48", "other"),
        (3, "amazon", "B0AAAAAAA3", "128", "preferred"), (3, "walmart", "300", "128", "preferred")]
    # 12 observations; the shared Amazon listing was read twice per run: the first read is kept
    assert c.execute("SELECT count(*) FROM observations").fetchone()[0] == 10
    kept = c.execute("SELECT o.run_id, o.list_price FROM observations o JOIN options p ON p.id = o.option_id "
                     "WHERE p.listing_id = 'B0AAAAAAA1' ORDER BY o.run_id").fetchall()
    assert kept == [(1, "1.10"), (2, "1.20")]
    assert c.execute("SELECT count(*) FROM evaluations").fetchone()[0] == 0  # rebuilt by `arbiter evaluate --all`
    notes = c.execute("SELECT p.store, p.listing_id, i.message FROM ignored_warnings i JOIN options p ON p.id = i.option_id "
                      "ORDER BY p.store").fetchall()
    assert notes == [("amazon", "B0AAAAAAA1", "note A"), ("walmart", "101", "page size 40 oz differs")]
    assert c.execute("PRAGMA foreign_key_check").fetchall() == []
    assert "items" not in {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def test_migration_without_grouping_keeps_items_as_they_are(db_path, tmp_path, monkeypatch):
    from alembic import command
    from arbiter.db.session import alembic_config
    command.upgrade(alembic_config(db_path), "0003")
    c = sqlite3.connect(db_path)
    c.execute("INSERT INTO items (id, name, active, amazon_asin, walmart_item_id, amazon_size, walmart_size, size_unit, "
              "default_qty, created_at) VALUES (7, 'Eggs', 0, 'B0AAAAAAA7', '700', '12', '18', 'count', 2, '2026-12-01')")
    c.commit()
    c.close()
    _groups(tmp_path, monkeypatch, "")
    upgrade(db_path)
    c = sqlite3.connect(db_path)
    assert c.execute("SELECT id, name, active FROM products").fetchall() == [(7, "Eggs", 0)]
    assert c.execute("SELECT store, size, qty, role, active FROM options ORDER BY store").fetchall() == [
        ("amazon", "12", 2, "preferred", 0), ("walmart", "18", 2, "preferred", 0)]


@pytest.mark.parametrize("groups, message", [
    ("", "already an option"),  # shared Amazon listing, items not grouped
    ("1,x,B,preferred,preferred,\n2,x,B,preferred,other,\n", "mark it shared"),
    ("1,x,B,preferred,preferred,\n2,x,B,shared,preferred,\n", "2 preferred walmart"),
    ("1,x,B,preferred,preferred,\n3,x,B,other,other,\n2,x,C,preferred,preferred,\n", "different units"),
    ("2,x,B,shared,preferred,\n", "no other row of this product"),
    ("9,x,B,preferred,preferred,\n", "no item 9"),
])
def test_migration_refuses_bad_grouping_and_changes_nothing(db_path, tmp_path, monkeypatch, groups, message):
    _old_db(db_path)
    _groups(tmp_path, monkeypatch, groups)
    with pytest.raises(Exception, match=message):
        upgrade(db_path)
    c = sqlite3.connect(db_path)
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "items" in tables and "products" not in tables
    assert c.execute("SELECT count(*) FROM observations").fetchone()[0] == 12
