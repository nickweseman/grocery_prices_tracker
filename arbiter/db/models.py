"""SQLAlchemy models for the tables in the spec."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, types
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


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


class Product(Base):
    """One thing the user buys (shown as an "item"). Its store listings are `options`."""

    __tablename__ = "products"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    category: Mapped[str | None] = mapped_column(String)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    size_unit: Mapped[str] = mapped_column(String, nullable=False)  # oz, fl_oz, count
    # Per-item overrides of sizes.suggest_larger_threshold / suggest_smaller_threshold.
    suggest_larger_threshold: Mapped[Decimal | None] = mapped_column(DecimalText)
    suggest_smaller_threshold: Mapped[Decimal | None] = mapped_column(DecimalText)
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    options: Mapped[list["Option"]] = relationship(
        back_populates="product", order_by="(Option.store, Option.role.desc(), Option.id)",
        cascade="all, delete-orphan", passive_deletes=True)

    def preferred(self, store: str) -> "Option | None":
        """The active preferred option at a store, if the item has one."""
        return next((o for o in self.options if o.store == store and o.role == "preferred" and o.active), None)

    def options_at(self, store: str) -> list["Option"]:
        return [o for o in self.options if o.store == store]


class Option(Base):
    """One listing at one store for a product. A listing belongs to exactly one product."""

    __tablename__ = "options"
    __table_args__ = (UniqueConstraint("store", "listing_id", name="uq_options_store_listing"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True)
    store: Mapped[str] = mapped_column(String, nullable=False)  # amazon | walmart
    listing_id: Mapped[str] = mapped_column(String, nullable=False)  # ASIN or Walmart item ID
    size: Mapped[Decimal] = mapped_column(DecimalText, nullable=False)  # in the product's size_unit
    qty: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    role: Mapped[str] = mapped_column(String, nullable=False, default="preferred")  # preferred | other
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    product: Mapped[Product] = relationship(back_populates="options")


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
    option_id: Mapped[int] = mapped_column(ForeignKey("options.id", ondelete="CASCADE"), nullable=False, index=True)
    store: Mapped[str] = mapped_column(String, nullable=False)  # copied from the option
    available: Mapped[bool] = mapped_column(Boolean, nullable=False)
    list_price: Mapped[Decimal | None] = mapped_column(DecimalText)
    sns_price: Mapped[Decimal | None] = mapped_column(DecimalText)
    coupon_type: Mapped[str | None] = mapped_column(String)  # pct | amount | NULL
    coupon_value: Mapped[Decimal | None] = mapped_column(DecimalText)  # pct as fraction: 0.15 = 15%
    # Amazon only: the page says the coupon also applies to the Subscribe & Save price.
    coupon_applies_to_sns: Mapped[bool | None] = mapped_column(Boolean)
    # Amazon only: False for a Subscribe & Save-only coupon ("applied at checkout to first order");
    # empty or True: the coupon lowers the cart price.
    coupon_applies_to_cart: Mapped[bool | None] = mapped_column(Boolean)
    walmart_cash: Mapped[Decimal | None] = mapped_column(DecimalText)
    sold_by: Mapped[str | None] = mapped_column(String)
    raw_size_text: Mapped[str | None] = mapped_column(String)
    scraped_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    parse_warnings: Mapped[str | None] = mapped_column(Text)


class Evaluation(Base):
    __tablename__ = "evaluations"

    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), primary_key=True)
    # The preferred options compared (None when the item has none at that store).
    amazon_option_id: Mapped[int | None] = mapped_column(ForeignKey("options.id", ondelete="SET NULL"))
    walmart_option_id: Mapped[int | None] = mapped_column(ForeignKey("options.id", ondelete="SET NULL"))
    amazon_effective_unit: Mapped[Decimal | None] = mapped_column(DecimalText)
    walmart_effective_unit: Mapped[Decimal | None] = mapped_column(DecimalText)
    winner: Mapped[str | None] = mapped_column(String)
    winner_channel: Mapped[str | None] = mapped_column(String)
    edge_pct: Mapped[Decimal | None] = mapped_column(DecimalText)
    cross_tier: Mapped[str | None] = mapped_column(String)
    # Size suggestions (see spec, Size options): another option and how much cheaper per unit it is.
    suggest_larger_option_id: Mapped[int | None] = mapped_column(ForeignKey("options.id", ondelete="SET NULL"))
    suggest_larger_pct: Mapped[Decimal | None] = mapped_column(DecimalText)
    suggest_smaller_option_id: Mapped[int | None] = mapped_column(ForeignKey("options.id", ondelete="SET NULL"))
    suggest_smaller_pct: Mapped[Decimal | None] = mapped_column(DecimalText)
    hist_percentile: Mapped[Decimal | None] = mapped_column(DecimalText)
    hist_tier: Mapped[str | None] = mapped_column(String)
    hist_n: Mapped[int | None] = mapped_column(Integer)


class CartPlan(Base):
    __tablename__ = "cart_plans"

    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), primary_key=True)
    option_id: Mapped[int] = mapped_column(ForeignKey("options.id", ondelete="CASCADE"), primary_key=True)
    store: Mapped[str] = mapped_column(String, nullable=False)  # copied from the option
    qty: Mapped[int] = mapped_column(Integer, nullable=False)
    source: Mapped[str] = mapped_column(String, nullable=False)  # approved | filler
    # How much of qty the app has put in the cart; a second add sends only qty - added_qty.
    added_qty: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    added_ok: Mapped[bool | None] = mapped_column(Boolean)
    added_at: Mapped[datetime | None] = mapped_column(DateTime)
    error: Mapped[str | None] = mapped_column(Text)


class SlotCheck(Base):
    """Amazon same-day grocery delivery, as seen at one moment (approved 2026-12-12).

    Amazon releases the day's delivery slots overnight or early morning; prices and orders are
    normal while they last. Later in the day it charges for delivery ("$4.99 delivery in 3 hours")
    or says items cannot be shipped. The timed check and each Amazon list export record what they
    saw, so the app can learn when slots open and close."""

    __tablename__ = "slot_checks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    checked_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow, index=True)
    source: Mapped[str] = mapped_column(String, nullable=False)  # check | export
    state: Mapped[str] = mapped_column(String, nullable=False)  # open | fee | full | blocked | signed_out | error
    asin: Mapped[str | None] = mapped_column(String)
    detail: Mapped[str | None] = mapped_column(Text)  # the delivery line or the reason


class IgnoredWarning(Base):
    """A "Needs attention" note the user chose to ignore: never shown again for that option.

    Matched on the exact message text, so a different problem (a new page size, another
    price jump) still shows."""

    __tablename__ = "ignored_warnings"

    option_id: Mapped[int] = mapped_column(ForeignKey("options.id", ondelete="CASCADE"), primary_key=True)
    message: Mapped[str] = mapped_column(Text, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
