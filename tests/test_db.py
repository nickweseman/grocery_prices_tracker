from decimal import Decimal

from sqlalchemy import inspect, select

from arbiter.db import Evaluation, Item, Observation, Run, make_engine, upgrade
from arbiter.items import ItemIn, add_item, delete_item
from tests.conftest import D

SPEC_COLUMNS = {
    "items": {"id", "name", "category", "active", "amazon_asin", "walmart_item_id", "amazon_size",
              "walmart_size", "size_unit", "default_qty", "notes", "created_at"},
    "runs": {"id", "started_at", "finished_at", "trigger", "status", "error_summary"},
    "observations": {"id", "run_id", "item_id", "store", "available", "list_price", "sns_price",
                     "coupon_type", "coupon_value", "coupon_applies_to_sns", "walmart_cash", "sold_by", "raw_size_text",
                     "scraped_at", "parse_warnings"},
    "evaluations": {"run_id", "item_id", "amazon_effective_unit", "walmart_effective_unit", "winner",
                    "winner_channel", "edge_pct", "cross_tier", "hist_percentile", "hist_tier", "hist_n"},
    "cart_plans": {"run_id", "item_id", "store", "qty", "source", "added_ok", "added_at", "error"},
    "ignored_warnings": {"item_id", "store", "message", "created_at"},
}


def test_migration_creates_spec_schema(db_path):
    upgrade(db_path)
    upgrade(db_path)  # idempotent
    insp = inspect(make_engine(db_path))
    for table, cols in SPEC_COLUMNS.items():
        assert {c["name"] for c in insp.get_columns(table)} == cols, table


def _item(session):
    return add_item(session, ItemIn(name="Milk", amazon_asin="B00EXAMPL2", walmart_item_id="10450114",
                                    amazon_size=D(128), walmart_size=D(128), size_unit="fl_oz"))


def test_decimals_round_trip_exactly(session):
    it = _item(session)
    run = Run(trigger="manual")
    session.add(run)
    session.flush()
    session.add(Observation(run_id=run.id, item_id=it.id, store="walmart", available=True,
                            list_price=D("3.48"), walmart_cash=D("0.10")))
    session.add(Observation(run_id=run.id, item_id=it.id, store="amazon", available=True,
                            list_price=D("3.99"), sns_price=D("3.79"), coupon_type="pct",
                            coupon_value=D("0.15"), coupon_applies_to_sns=True))
    session.add(Evaluation(run_id=run.id, item_id=it.id, walmart_effective_unit=D("2.6474"),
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


def test_delete_item_removes_history(session):
    it = _item(session)
    run = Run(trigger="manual")
    session.add(run)
    session.flush()
    session.add(Observation(run_id=run.id, item_id=it.id, store="amazon", available=False))
    session.add(Evaluation(run_id=run.id, item_id=it.id))
    session.commit()
    from arbiter.db import IgnoredWarning
    session.add(IgnoredWarning(item_id=it.id, store="amazon", message="size not understood: 'Bite'"))
    session.commit()
    delete_item(session, it.id)
    assert session.scalars(select(IgnoredWarning)).all() == []
    assert session.scalars(select(Observation)).all() == []
    assert session.scalars(select(Evaluation)).all() == []
    assert session.get(Item, it.id) is None
    assert session.get(Run, run.id) is not None
