"""SQLAlchemy models for the tables in the spec."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, types
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class DecimalText(types.TypeDecorator):
    """Exact Decimal stored as TEXT (SQLite has no native decimal type)."""

    impl = String
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        return str(Decimal(value))

    def process_result_value(self, value, dialect):
        return None if value is None else Decimal(value)


class Base(DeclarativeBase):
    pass


class Item(Base):
    __tablename__ = "items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    category: Mapped[str | None] = mapped_column(String)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    amazon_asin: Mapped[str] = mapped_column(String(10), nullable=False)
    walmart_item_id: Mapped[str] = mapped_column(String, nullable=False)
    amazon_size: Mapped[Decimal] = mapped_column(DecimalText, nullable=False)
    walmart_size: Mapped[Decimal] = mapped_column(DecimalText, nullable=False)
    size_unit: Mapped[str] = mapped_column(String, nullable=False)  # oz, fl_oz, count
    default_qty: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class Run(Base):
    __tablename__ = "runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    trigger: Mapped[str] = mapped_column(String, nullable=False)  # schedule | manual
    status: Mapped[str] = mapped_column(String, nullable=False, default="running")
    error_summary: Mapped[str | None] = mapped_column(Text)


class Observation(Base):
    __tablename__ = "observations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), nullable=False, index=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("items.id", ondelete="CASCADE"), nullable=False, index=True)
    store: Mapped[str] = mapped_column(String, nullable=False)
    available: Mapped[bool] = mapped_column(Boolean, nullable=False)
    list_price: Mapped[Decimal | None] = mapped_column(DecimalText)
    sns_price: Mapped[Decimal | None] = mapped_column(DecimalText)
    coupon_type: Mapped[str | None] = mapped_column(String)  # pct | amount | NULL
    coupon_value: Mapped[Decimal | None] = mapped_column(DecimalText)  # pct as fraction: 0.15 = 15%
    # Amazon only: the page says the coupon also applies to the Subscribe & Save price.
    coupon_applies_to_sns: Mapped[bool | None] = mapped_column(Boolean)
    walmart_cash: Mapped[Decimal | None] = mapped_column(DecimalText)
    sold_by: Mapped[str | None] = mapped_column(String)
    raw_size_text: Mapped[str | None] = mapped_column(String)
    scraped_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    parse_warnings: Mapped[str | None] = mapped_column(Text)


class Evaluation(Base):
    __tablename__ = "evaluations"

    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), primary_key=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("items.id", ondelete="CASCADE"), primary_key=True)
    amazon_effective_unit: Mapped[Decimal | None] = mapped_column(DecimalText)
    walmart_effective_unit: Mapped[Decimal | None] = mapped_column(DecimalText)
    winner: Mapped[str | None] = mapped_column(String)
    winner_channel: Mapped[str | None] = mapped_column(String)
    edge_pct: Mapped[Decimal | None] = mapped_column(DecimalText)
    cross_tier: Mapped[str | None] = mapped_column(String)
    hist_percentile: Mapped[Decimal | None] = mapped_column(DecimalText)
    hist_tier: Mapped[str | None] = mapped_column(String)
    hist_n: Mapped[int | None] = mapped_column(Integer)


class CartPlan(Base):
    __tablename__ = "cart_plans"

    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), primary_key=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("items.id", ondelete="CASCADE"), primary_key=True)
    store: Mapped[str] = mapped_column(String, primary_key=True)
    qty: Mapped[int] = mapped_column(Integer, nullable=False)
    source: Mapped[str] = mapped_column(String, nullable=False)  # approved | filler
    added_ok: Mapped[bool | None] = mapped_column(Boolean)
    added_at: Mapped[datetime | None] = mapped_column(DateTime)
    error: Mapped[str | None] = mapped_column(Text)


class IgnoredWarning(Base):
    """A "Needs attention" note the user chose to ignore: never shown again for that item and store.

    Matched on the exact message text, so a different problem (a new page size, another
    price jump) still shows."""

    __tablename__ = "ignored_warnings"

    item_id: Mapped[int] = mapped_column(ForeignKey("items.id", ondelete="CASCADE"), primary_key=True)
    store: Mapped[str] = mapped_column(String, primary_key=True)
    message: Mapped[str] = mapped_column(Text, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
