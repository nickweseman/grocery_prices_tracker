"""Free-shipping filler pass (spec: Cart building and free-shipping filler pass).

Pure planning, no database or browser: given the items of a run (with every option that has a
price today) and the approved plan, find moves of near-tie items to a short store and suggest
extras, so the Amazon cart clears its minimum and the Walmart cart clears its own.

Subtotals are pre-tax cart prices after coupons and Walmart Cash, times quantity, before card
cashback. Subscribe & Save picks are never in the plan. A store with nothing planned has no
order, so it has no minimum to meet (it is never "short").
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from decimal import ROUND_HALF_UP, Decimal
from itertools import combinations

from arbiter.config import Cashback, Filler, Minimums

STORES = ("amazon", "walmart")
MAX_CANDIDATES = 30  # spec: with 30 or fewer candidates, search every subset of up to max_moves
EXTRAS_PER_KIND = 5
ZERO = Decimal(0)


@dataclass(frozen=True)
class Pick:
    """One option of an item with a cart price in this run."""

    option_id: int
    store: str
    listing_id: str
    size: Decimal
    qty: int  # the option's usual quantity
    price: Decimal  # one unit in the cart, after coupons / Walmart Cash, before cashback
    preferred: bool
    label: str  # e.g. "Amazon 16 oz"
    unit_cents: Decimal | None = None  # cart purchase, after card cashback
    unit: str = ""  # "oz", "fl oz", "ct"


@dataclass
class ItemInfo:
    product_id: int
    name: str
    winner: str | None  # store of the preferred winner, or None
    edge: Decimal | None  # None: "only option" (or no winner)
    sns: bool  # the winner is Amazon Subscribe & Save (never carted)
    picks: list[Pick] = field(default_factory=list)

    def pick(self, option_id: int) -> Pick | None:
        return next((p for p in self.picks if p.option_id == option_id), None)

    def preferred_at(self, store: str) -> Pick | None:
        return next((p for p in self.picks if p.store == store and p.preferred), None)


@dataclass(frozen=True)
class Line:
    """One item in the plan: an option and a quantity."""

    item: ItemInfo
    pick: Pick
    qty: int
    source: str = "approved"  # approved | filler
    added_qty: int = 0  # already put in the cart by the app for this run

    @property
    def store(self) -> str:
        return self.pick.store

    @property
    def cost(self) -> Decimal:
        return self.pick.price * self.qty

    @property
    def locked(self) -> bool:
        """Already in a cart: its option can no longer change (only its quantity can rise)."""
        return self.added_qty > 0


@dataclass(frozen=True)
class Move:
    """Switch an approved item from the giving store to its preferred option at the short store."""

    product_id: int
    name: str
    from_pick: Pick
    from_qty: int
    to_pick: Pick
    to_qty: int
    extra_cost: Decimal  # dollars after card cashback (the item's edge in dollars)

    @property
    def add(self) -> Decimal:
        return self.to_pick.price * self.to_qty

    @property
    def remove(self) -> Decimal:
        return self.from_pick.price * self.from_qty

    @property
    def key(self) -> str:
        return f"{self.product_id}:{self.to_pick.option_id}:{self.to_qty}"


@dataclass(frozen=True)
class Extra:
    """A suggested extra for a short store; added only if the user ticks it."""

    kind: str  # qty | size | near_tie | winner
    store: str
    product_id: int
    name: str
    pick: Pick
    qty: int  # the line's quantity after the change
    add: Decimal  # change in the store's subtotal
    from_pick: Pick | None = None  # size switch: the option replaced
    detail: str = ""  # prices and savings behind the suggestion

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.product_id}:{self.pick.option_id}:{self.qty}"

    @property
    def text(self) -> str:
        if self.kind == "qty":
            return f"Buy {self.qty} of {self.name} ({self.pick.label}) instead of {self.qty - 1}"
        if self.kind == "size":
            return f"Take the {self.pick.label} {self.name} instead of the {self.from_pick.label}"
        if self.kind == "near_tie":
            return f"Add {self.name} ({self.pick.label}, qty {self.qty}): near-tie item"
        return f"Add {self.name} ({self.pick.label}, qty {self.qty}): {self.store.title()} is its cheaper store"


@dataclass
class FillerResult:
    subtotals: dict[str, Decimal]
    short: dict[str, Decimal]  # store -> amount short of its minimum, for stores with an order
    moves: list[Move]  # the chosen move set (pre-selected)
    extras: list[Extra]  # suggestions, in the spec's order

    @property
    def needed(self) -> bool:
        return bool(self.short)


def subtotals(lines: list[Line]) -> dict[str, Decimal]:
    out = {s: ZERO for s in STORES}
    for line in lines:
        out[line.store] += line.cost
    return out


def shortfalls(lines: list[Line], minimums: Minimums) -> dict[str, Decimal]:
    """Amount each store with an order is short of its minimum."""
    sub = subtotals(lines)
    out: dict[str, Decimal] = {}
    for store in STORES:
        has_order = any(line.store == store for line in lines)
        minimum = getattr(minimums, store)
        if has_order and sub[store] < minimum:
            out[store] = minimum - sub[store]
    return out


def scaled_qty(qty: int, from_size: Decimal, to_size: Decimal) -> int:
    """The quantity of another size that buys about the same amount (at least 1)."""
    if to_size <= 0:
        return max(1, qty)
    q = (Decimal(qty) * from_size / to_size).quantize(Decimal(1), ROUND_HALF_UP)
    return max(1, int(q))


def _after_cashback(store: str, dollars: Decimal, cashback: Cashback) -> Decimal:
    return dollars * (Decimal(1) - getattr(cashback, store))


def move_candidates(lines: list[Line], short: str, tolerance: Decimal, cashback: Cashback) -> list[Move]:
    giving = "walmart" if short == "amazon" else "amazon"
    out: list[Move] = []
    for line in lines:
        item = line.item
        if line.store != giving or line.locked or item.edge is None or item.edge > tolerance:
            continue
        to = item.preferred_at(short)
        if to is None:
            continue
        to_qty = scaled_qty(line.qty, line.pick.size, to.size)
        extra = (_after_cashback(short, to.price * to_qty, cashback)
                 - _after_cashback(giving, line.cost, cashback))
        out.append(Move(item.product_id, item.name, line.pick, line.qty, to, to_qty, extra))
    return out


def best_moves(candidates: list[Move], shortfall: Decimal, giving_subtotal: Decimal, giving_min: Decimal,
               max_moves: int) -> list[Move]:
    """The move set that covers the shortfall at the lowest extra cost (ties: fewest moves), never
    taking the giving store below its own minimum. Empty when no set covers the shortfall."""
    pool = sorted(candidates, key=lambda m: (m.extra_cost, m.product_id))[:MAX_CANDIDATES]
    best: tuple[Decimal, int, tuple[Move, ...]] | None = None
    for n in range(1, min(max_moves, len(pool)) + 1):
        for combo in combinations(pool, n):
            if sum((m.add for m in combo), ZERO) < shortfall:
                continue
            if giving_subtotal - sum((m.remove for m in combo), ZERO) < giving_min:
                continue
            key = (sum((m.extra_cost for m in combo), ZERO), n, combo)
            if best is None or key[:2] < best[:2]:
                best = key
    return list(best[2]) if best else []


def apply_moves(lines: list[Line], moves: list[Move]) -> list[Line]:
    by_product = {m.product_id: m for m in moves}
    out: list[Line] = []
    for line in lines:
        m = by_product.get(line.item.product_id)
        out.append(replace(line, pick=m.to_pick, qty=m.to_qty, source="filler") if m else line)
    return out


def _money(d: Decimal) -> str:
    return f"${d:.2f}"


def _per_unit(p: Pick) -> str:
    return f"{p.unit_cents:.2f}¢/{p.unit}" if p.unit_cents is not None else "?"


def compare(a: Pick, b: Pick, qty: int, against: str) -> str:
    """Buying `qty` of `a` against the same amount bought as `b`: per unit and in dollars, both
    after card cashback. `against` ends the sentence ("against Walmart for the same amount").
    Empty when a unit price is missing."""
    if a.unit_cents is None or b.unit_cents is None or b.unit_cents == 0:
        return ""
    pct = (Decimal(1) - a.unit_cents / b.unit_cents) * 100
    dollars = (b.unit_cents - a.unit_cents) * a.size * qty / 100
    if pct >= 0:
        return f"{pct:.0f}% cheaper per {a.unit}, saves {_money(dollars)} {against}"
    return f"{-pct:.0f}% dearer per {a.unit}, costs {_money(-dollars)} more {against}"


def extra_detail(item: ItemInfo, kind: str, store: str, p: Pick, qty: int, from_pick: Pick | None) -> str:
    """The prices behind a suggestion, e.g. "Amazon 48 oz $10.99 (21.75¢/oz) vs Walmart 48 oz $10.97
    (22.25¢/oz): 2% cheaper per oz, saves $0.24 against Walmart for the same amount"."""
    here = f"{p.label} {_money(p.price)} ({_per_unit(p)})"
    if kind == "size" and from_pick is not None:
        size = from_pick.label.split(" ", 1)[-1]
        vs = compare(p, from_pick, qty, f"against the same amount as the {size}")
        return f"{here} vs {from_pick.label} {_money(from_pick.price)} ({_per_unit(from_pick)})" + (f": {vs}" if vs else "")
    other = item.preferred_at("walmart" if store == "amazon" else "amazon")
    if other is None:
        return f"{here}; not sold at the other store"
    where = other.store.title()
    against = f"on the extra one against {where}" if kind == "qty" else f"against {where} for the same amount"
    vs = compare(p, other, 1 if kind == "qty" else qty, against)
    return f"{here} vs {other.label} {_money(other.price)} ({_per_unit(other)})" + (f": {vs}" if vs else "")


def suggest_extras(items: list[ItemInfo], lines: list[Line], store: str, subtotal: Decimal, minimum: Decimal,
                   tolerance: Decimal) -> list[Extra]:
    """Extras for one short store, in the spec's order: raise a quantity, switch to a larger
    size, add an unapproved near-tie item, add an unapproved item whose winner is this store.
    Within each kind, the smallest overshoot of the minimum first (those that reach it before
    those that do not)."""
    planned = {line.item.product_id: line for line in lines}
    by_kind: dict[str, list[Extra]] = {k: [] for k in ("qty", "size", "near_tie", "winner")}
    for line in lines:
        if line.store != store:
            continue
        item, p = line.item, line.pick
        by_kind["qty"].append(Extra("qty", store, item.product_id, item.name, p, line.qty + 1, p.price,
                                    detail=extra_detail(item, "qty", store, p, 1, None)))
        if line.locked:
            continue
        for big in item.picks:
            if big.store == store and big.size > p.size and big.option_id != p.option_id:
                by_kind["size"].append(Extra("size", store, item.product_id, item.name, big, big.qty,
                                             big.price * big.qty - line.cost, from_pick=p,
                                             detail=extra_detail(item, "size", store, big, big.qty, p)))
    for item in items:
        if item.product_id in planned or item.winner is None or item.sns:
            continue
        p = item.preferred_at(store)
        if p is None:
            continue
        if item.edge is not None and item.edge <= tolerance:
            by_kind["near_tie"].append(Extra("near_tie", store, item.product_id, item.name, p, p.qty, p.price * p.qty,
                                             detail=extra_detail(item, "near_tie", store, p, p.qty, None)))
        elif item.winner == store:
            by_kind["winner"].append(Extra("winner", store, item.product_id, item.name, p, p.qty, p.price * p.qty,
                                           detail=extra_detail(item, "winner", store, p, p.qty, None)))

    def rank(e: Extra):
        after = subtotal + e.add
        return (after < minimum, abs(after - minimum), e.name)

    out: list[Extra] = []
    for kind in ("qty", "size", "near_tie", "winner"):
        out += sorted((e for e in by_kind[kind] if e.add > 0), key=rank)[:EXTRAS_PER_KIND]
    return out


def plan_filler(items: list[ItemInfo], lines: list[Line], minimums: Minimums, filler: Filler,
                cashback: Cashback) -> FillerResult:
    sub = subtotals(lines)
    short = shortfalls(lines, minimums)
    moves: list[Move] = []
    if len(short) == 1:
        [store] = short
        giving = "walmart" if store == "amazon" else "amazon"
        cands = move_candidates(lines, store, filler.tolerance, cashback)
        moves = best_moves(cands, short[store], sub[giving], getattr(minimums, giving), filler.max_moves)
    after = apply_moves(lines, moves)
    sub_after = subtotals(after)
    extras: list[Extra] = []
    for store in shortfalls(after, minimums):
        extras += suggest_extras(items, after, store, sub_after[store], getattr(minimums, store), filler.tolerance)
    return FillerResult(sub, short, moves, extras)


def apply_choices(items: list[ItemInfo], lines: list[Line], move_keys: set[str], extra_keys: set[str],
                  cashback: Cashback, tolerance: Decimal) -> tuple[list[Line], list[str]]:
    """The final plan: the approved lines with the ticked moves and extras applied.

    Keys come from the confirmation form; each is checked against what the planner would
    offer, so a tampered or stale key is skipped with a note instead of trusted."""
    notes: list[str] = []
    by_id = {i.product_id: i for i in items}
    out = {line.item.product_id: line for line in lines}
    for short in STORES:
        for m in move_candidates(list(out.values()), short, tolerance, cashback):
            if m.key in move_keys:
                out[m.product_id] = replace(out[m.product_id], pick=m.to_pick, qty=m.to_qty, source="filler")
                move_keys.discard(m.key)
    for key in sorted(extra_keys):
        try:
            kind, pid, oid, qty = key.split(":")
            pid, oid, qty = int(pid), int(oid), int(qty)
        except ValueError:
            notes.append(f"skipped a suggestion that could not be read: {key!r}")
            continue
        item = by_id.get(pid)
        pick = item.pick(oid) if item else None
        if item is None or pick is None or not 1 <= qty <= 99 or kind not in ("qty", "size", "near_tie", "winner"):
            notes.append(f"skipped a suggestion that no longer applies: {key!r}")
            continue
        line = out.get(pid)
        if kind == "qty":
            if line is None or line.pick.option_id != oid:
                notes.append(f"skipped raising the quantity of {item.name}: it is no longer in the plan at that size")
                continue
            out[pid] = replace(line, qty=max(line.qty, qty))
        elif kind == "size":
            if line is None or line.locked or line.store != pick.store:
                notes.append(f"skipped switching {item.name} to another size: it is already in the cart")
                continue
            out[pid] = replace(line, pick=pick, qty=qty, source="filler")
        else:
            if line is not None:
                notes.append(f"{item.name} is already in the plan; the suggestion to add it was skipped")
                continue
            out[pid] = Line(item, pick, qty, source="filler")
    if move_keys:
        notes.append(f"{len(move_keys)} move(s) no longer apply and were skipped")
    return list(out.values()), notes
