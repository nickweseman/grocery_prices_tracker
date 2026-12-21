"""Settings loaded from config.yaml and validated with Pydantic.

Money and rate values are parsed as Decimal so the pricing math never touches floats.
"""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.yaml"
DATA_DIR = PROJECT_ROOT / "data"
DEFAULT_DB_PATH = DATA_DIR / "arbiter.db"

Fraction = Annotated[Decimal, Field(ge=0, le=1)]
Money = Annotated[Decimal, Field(ge=0)]


def _to_decimal(v):
    # YAML yields floats; go through str so 0.02625 stays exactly 0.02625.
    if isinstance(v, float):
        return Decimal(str(v))
    return v


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Cashback(_Section):
    amazon: Fraction = Decimal("0.05")
    walmart: Fraction = Decimal("0.02625")
    _dec = field_validator("*", mode="before")(_to_decimal)


class Minimums(_Section):
    amazon: Money = Decimal("25.00")
    walmart: Money = Decimal("35.00")
    _dec = field_validator("*", mode="before")(_to_decimal)


class Tiers(_Section):
    strong_buy_edge: Fraction = Decimal("0.10")
    buy_edge: Fraction = Decimal("0.04")
    preselect: list[Literal["strong_buy", "buy", "neutral"]] = ["strong_buy", "buy"]

    @field_validator("strong_buy_edge", "buy_edge", mode="before")
    @classmethod
    def _dec(cls, v):
        return _to_decimal(v)

    @model_validator(mode="after")
    def _order(self):
        if self.buy_edge > self.strong_buy_edge:
            raise ValueError("tiers.buy_edge must not exceed tiers.strong_buy_edge")
        return self


class History(_Section):
    min_obs: int = Field(8, ge=1)
    great_pct: Fraction = Decimal("0.20")
    high_pct: Fraction = Decimal("0.20")
    window_days: int = Field(365, ge=1)

    @field_validator("great_pct", "high_pct", mode="before")
    @classmethod
    def _dec(cls, v):
        return _to_decimal(v)

    @model_validator(mode="after")
    def _sum(self):
        if self.great_pct + self.high_pct > 1:
            raise ValueError("history.great_pct + history.high_pct must not exceed 1")
        return self


class Filler(_Section):
    tolerance: Fraction = Decimal("0.01")
    max_moves: int = Field(4, ge=0)

    @field_validator("tolerance", mode="before")
    @classmethod
    def _dec(cls, v):
        return _to_decimal(v)


def _range_validator(v):
    if len(v) != 2 or v[0] > v[1]:
        raise ValueError("must be [min, max] with min <= max")
    return v


class Browser(_Section):
    channel: str = "msedge"
    profile_dir: str = "%LOCALAPPDATA%/arbiter/browser-profile"
    headless: bool = False
    page_delay_sec: list[float] = [6, 15]
    burst_pause_sec: list[float] = [30, 90]
    burst_every_pages: list[int] = [8, 12]
    max_pages_per_store: int = Field(200, ge=1)

    _ranges = field_validator("page_delay_sec", "burst_pause_sec", "burst_every_pages")(
        _range_validator
    )


TIME_OF_DAY = r"^([01]\d|2[0-3]):[0-5]\d$"


class Schedule(_Section):
    # The daily automated Amazon read. Off since 2026-12-12 (Amazon's bot check stopped it three
    # mornings running): Amazon prices come from the user's Amazon List export instead.
    amazon_read: bool = False
    daily_at: str = Field("06:00", pattern=TIME_OF_DAY)
    blocked_retry_min: int = Field(20, ge=1)


class Web(_Section):
    host: Literal["127.0.0.1", "localhost"] = "127.0.0.1"  # the app answers on this computer only
    port: int = Field(8765, ge=1, le=65535)


class Sanity(_Section):
    max_price_jump: Annotated[Decimal, Field(ge=0)] = Decimal("0.50")
    _dec = field_validator("*", mode="before")(_to_decimal)


class Sizes(_Section):
    # Suggest another size of an item when it is this much cheaper per unit than the preferred
    # winner: a larger size only when clearly cheaper, a smaller one when the same or cheaper.
    suggest_larger_threshold: Fraction = Decimal("0.25")
    suggest_smaller_threshold: Fraction = Decimal("0")
    _dec = field_validator("*", mode="before")(_to_decimal)


class Walmart(_Section):
    # One Walmart List holding every tracked item. When set, Walmart prices are read from
    # this single page instead of one product page per item (which Walmart's bot check blocks).
    list_url: str | None = Field(None, pattern=r"^https://www\.walmart\.com/lists/")
    # Folder the bookmarklet's export (Walmart-List-*.tsv) lands in; the web app picks new exports
    # up from it. None: the Windows Downloads folder.
    export_dir: str | None = None
    # Daily staged automated export of `walmart.list_url` (one page per scheduled slot, stitched
    # into a single Walmart-List-*.tsv in Downloads once all pages are collected). Takes effect
    # after `arbiter schedule install`.
    export_enabled: bool = True
    export_times: list[Annotated[str, Field(pattern=TIME_OF_DAY)]] = [
        "04:15", "05:15", "06:15", "07:15", "08:15", "09:15",
    ]


class Amazon(_Section):
    # The Amazon List holding every tracked listing (the user exports it with a bookmarklet,
    # or the daily scheduled export task saves it automatically).
    list_url: str | None = Field(None, pattern=r"^https://www\.amazon\.com/hz/wishlist/ls/")
    # An Amazon list export has no Subscribe & Save price: use the S&S discount from a product-page
    # read at most this many days old.
    sns_carry_days: int = Field(30, ge=0)
    # Daily automated export of `amazon.list_url` to the Downloads / export folder (24-hour HH:MM).
    # Takes effect after `arbiter schedule install`.
    export_enabled: bool = True
    export_at: str = Field("07:30", pattern=TIME_OF_DAY)


class Slots(_Section):
    # The timed check of Amazon same-day grocery delivery: one product page at each of these
    # times (24-hour HH:MM). Takes effect after `arbiter schedule install`.
    enabled: bool = True
    # A Windows toast when the slot state changes (free / free next day / paid / none).
    notify: bool = True
    times: list[Annotated[str, Field(pattern=TIME_OF_DAY)]] = [
        "05:00", "06:00", "07:00", "08:00", "09:00", "10:00", "11:00", "12:00", "13:00", "14:00", "15:00",
        "20:00", "22:00", "23:00", "00:00", "01:00",
    ]
    # Pin one listing to check every time; null = round-robin active Amazon grocery listings
    # (Produce, Dairy, Deli, Frozen), skipping any that returned 30-minute delivery.
    probe_asin: str | None = Field(None, pattern=r"^[A-Z0-9]{10}$")


class Settings(_Section):
    cashback: Cashback = Cashback()
    minimums: Minimums = Minimums()
    tiers: Tiers = Tiers()
    history: History = History()
    filler: Filler = Filler()
    browser: Browser = Browser()
    schedule: Schedule = Schedule()
    web: Web = Web()
    sanity: Sanity = Sanity()
    sizes: Sizes = Sizes()
    walmart: Walmart = Walmart()
    amazon: Amazon = Amazon()
    slots: Slots = Slots()


def load_settings(path: Path | str | None = None) -> Settings:
    """Load and validate config.yaml. Missing file or missing keys fall back to defaults."""
    path = Path(path) if path else DEFAULT_CONFIG_PATH
    if not path.exists():
        return Settings()
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return Settings.model_validate(raw)
