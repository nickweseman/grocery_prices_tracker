"""Historical tier: how today's effective unit price compares with this item's own past.

Reading of the spec (approved 2026-12-08):
- The series is each run's preferred winner's effective unit price, whichever store won
  that run (one point per run with a winner), within the last `window_days`.
  Today's point is not part of the comparison set.
- n counts today's point plus the past points in the window; the tier is hidden
  ("Building history, n/min_obs") until n >= min_obs.
- Percentile = (past points above today + half of past points equal to today) / past points
  (1.0 = cheaper than every past price). Ties count half so a price that never changes
  lands at 0.5 (Typical) instead of Great or High.
  Great when percentile >= 1 − great_pct; High when percentile <= high_pct.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Iterable

from arbiter.config import History
from arbiter.pricing.tiers import HistTier

PCT_PLACES = Decimal("0.0001")


@dataclass(frozen=True)
class PricePoint:
    at: datetime
    unit: Decimal


@dataclass(frozen=True)
class HistResult:
    tier: HistTier
    percentile: Decimal | None
    n: int

    def label(self, cfg: History) -> str:
        if self.tier == "building":
            return f"Building history, {self.n}/{cfg.min_obs}"
        return {"great": "Great price", "typical": "Typical", "high": "High price"}[self.tier]


def window(points: Iterable[PricePoint], now: datetime, days: int) -> list[PricePoint]:
    cutoff = now - timedelta(days=days)
    return [p for p in points if cutoff <= p.at < now]


def percentile(today: Decimal, past: list[Decimal]) -> Decimal:
    """Share of past points above today's price, counting points equal to today as half."""
    if not past:
        raise ValueError("no past points")
    above = sum(1 for p in past if p > today)
    equal = sum(1 for p in past if p == today)
    return ((Decimal(above) + Decimal(equal) / 2) / Decimal(len(past))).quantize(PCT_PLACES)


def historical_tier(today: Decimal, past_points: Iterable[PricePoint], now: datetime, cfg: History) -> HistResult:
    past = [p.unit for p in window(past_points, now, cfg.window_days)]
    n = len(past) + 1
    if n < cfg.min_obs or not past:
        return HistResult("building", None, n)
    pct = percentile(today, past)
    if pct >= 1 - cfg.great_pct:
        tier: HistTier = "great"
    elif pct <= cfg.high_pct:
        tier = "high"
    else:
        tier = "typical"
    return HistResult(tier, pct, n)


def is_all_time_low(today: Decimal, all_past_units: Iterable[Decimal]) -> bool:
    """Today's unit price is strictly below every price ever recorded for the item at either store.

    A tie with the previous low is not a new low, so a price that never changes never shows
    the marker. Needs at least one past point; the first observation is not an all-time low.
    """
    past = list(all_past_units)
    return bool(past) and today < min(past)
