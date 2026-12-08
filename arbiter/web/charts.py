"""Price-history data for the web pages: the review's sparklines and the item page's chart.

Sparklines are small SVGs drawn here (approved 2026-12-08), so the review needs no script per
row; the item page's chart is drawn by Chart.js from `item_chart_data`.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from markupsafe import Markup, escape
from sqlalchemy import select
from sqlalchemy.orm import Session

from arbiter.db.models import Evaluation, Product, Run
from arbiter.evaluate import winner_unit_of

SPARK_DAYS = 90
SPARK_W, SPARK_H, SPARK_PAD = 84, 22, 3


def history_series(session: Session, product_ids: list[int], run: Run,
                   days: int = SPARK_DAYS) -> dict[int, list[tuple[datetime, Decimal]]]:
    """Each item's history points (each run's preferred winner's unit price) from the `days`
    before `run` up to and including `run` itself, oldest first."""
    if not product_ids:
        return {}
    since = run.started_at - timedelta(days=days)
    rows = session.execute(
        select(Run.started_at, Evaluation).join(Run, Run.id == Evaluation.run_id)
        .where(Evaluation.product_id.in_(product_ids), Evaluation.winner.is_not(None),
               Run.started_at >= since, Run.started_at <= run.started_at)
        .order_by(Run.started_at, Run.id)
    ).all()
    out: dict[int, list[tuple[datetime, Decimal]]] = defaultdict(list)
    for at, ev in rows:
        u = winner_unit_of(ev)
        if u is not None:
            out[ev.product_id].append((at, u))
    return dict(out)


def sparkline_svg(points: list[tuple[datetime, Decimal]], unit: str, days: int = SPARK_DAYS) -> Markup:
    """A small line of the item's prices over time, with the newest point marked.

    x is time from the first point to the last (runs are not evenly spaced); y runs from the
    lowest to the highest price shown, so a flat series draws a flat line through the middle."""
    if not points:
        return Markup("")
    t0, t1 = points[0][0], points[-1][0]
    span = (t1 - t0).total_seconds()
    lo, hi = min(u for _, u in points), max(u for _, u in points)
    w, h, pad = SPARK_W, SPARK_H, SPARK_PAD

    def xy(at: datetime, u: Decimal) -> tuple[float, float]:
        x = pad + ((at - t0).total_seconds() / span * (w - 2 * pad) if span else (w - 2 * pad))
        y = h / 2 if hi == lo else pad + float((hi - u) / (hi - lo)) * (h - 2 * pad)
        return round(x, 1), round(y, 1)

    coords = [xy(at, u) for at, u in points]
    last = coords[-1]
    title = (f"Last {days} days: {len(points)} price{'s' if len(points) != 1 else ''}, "
             f"{lo:.2f}¢ to {hi:.2f}¢ per {unit}; this run {points[-1][1]:.2f}¢")
    line = ""
    if len(coords) > 1:
        line = (f'<polyline class="spark-line" points="{" ".join(f"{x},{y}" for x, y in coords)}" '
                'fill="none" stroke-width="1.5" stroke-linejoin="round" stroke-linecap="round"/>')
    return Markup(
        f'<svg class="spark" width="{w}" height="{h}" viewBox="0 0 {w} {h}" role="img" aria-label="{escape(title)}">'
        f'<title>{escape(title)}</title>{line}'
        f'<circle class="spark-dot" cx="{last[0]}" cy="{last[1]}" r="2.5"/></svg>'
    )


def _ms(at: datetime) -> int:
    """Epoch milliseconds of a stored (naive UTC) time, for the browser to show in local time."""
    return int(at.replace(tzinfo=timezone.utc).timestamp() * 1000)


def item_chart_data(session: Session, product: Product) -> dict:
    """Effective unit price of the preferred option at each store in every run, for Chart.js.

    A run where a store had no price leaves a gap in that store's line."""
    rows = session.execute(
        select(Run.id, Run.started_at, Evaluation).join(Run, Run.id == Evaluation.run_id)
        .where(Evaluation.product_id == product.id).order_by(Run.started_at, Run.id)
    ).all()
    runs, amazon, walmart = [], [], []
    for run_id, at, ev in rows:
        if ev.amazon_effective_unit is None and ev.walmart_effective_unit is None:
            continue
        x = _ms(at)
        runs.append({"x": x, "run": run_id, "winner": ev.winner})
        amazon.append({"x": x, "y": float(ev.amazon_effective_unit) if ev.amazon_effective_unit is not None else None})
        walmart.append({"x": x, "y": float(ev.walmart_effective_unit) if ev.walmart_effective_unit is not None else None})
    return {"runs": runs, "amazon": amazon, "walmart": walmart}
