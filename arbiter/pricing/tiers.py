"""Cross-store tier from today's edge, and the review-screen default sort."""
from __future__ import annotations

from decimal import Decimal
from typing import Literal

from arbiter.config import Tiers

CrossTier = Literal["strong_buy", "buy", "neutral"]
HistTier = Literal["great", "typical", "high", "building"]

CROSS_RANK: dict[str, int] = {"strong_buy": 0, "buy": 1, "neutral": 2}
HIST_RANK: dict[str, int] = {"great": 0, "typical": 1, "high": 2, "building": 3}


def cross_store_tier(edge: Decimal | None, tiers: Tiers) -> CrossTier:
    """Strong Buy at edge >= strong_buy_edge, Buy at >= buy_edge, else Neutral.

    No edge (only one store available) is Neutral. There is no dollar minimum.
    """
    if edge is None:
        return "neutral"
    if edge >= tiers.strong_buy_edge:
        return "strong_buy"
    if edge >= tiers.buy_edge:
        return "buy"
    return "neutral"


def preselected(tier: CrossTier | None, tiers: Tiers) -> bool:
    return tier is not None and tier in tiers.preselect


def review_sort_key(cross_tier: str | None, hist_tier: str | None, edge: Decimal | None):
    """Cross-store tier (Strong Buy first), then historical tier (Great first), then edge desc."""
    return (
        CROSS_RANK.get(cross_tier or "neutral", 3),
        HIST_RANK.get(hist_tier or "building", 4),
        -(edge if edge is not None else Decimal(0)),
    )
