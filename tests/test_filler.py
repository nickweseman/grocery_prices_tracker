"""Free-shipping filler planner (pure: no database, no browser)."""
from decimal import Decimal

from arbiter.config import Settings
from arbiter.filler import (
    ItemInfo, Line, Pick, apply_choices, best_moves, move_candidates, plan_filler, scaled_qty, shortfalls, subtotals,
)
from tests.conftest import D

S = Settings()
_ids = iter(range(1, 10_000))


def pick(store, price, size=16, qty=1, preferred=True):
    return Pick(next(_ids), store, f"L{store[0]}{price}", D(size), qty, D(price), preferred, f"{store.title()} {size} oz")


def item(pid, name, amazon=None, walmart=None, winner=None, edge=None, others=(), sns=False):
    """An item with preferred picks (prices) at each store; the winner defaults to the cheaper."""
    picks = []
    if amazon is not None:
        picks.append(pick("amazon", amazon))
    if walmart is not None:
        picks.append(pick("walmart", walmart))
    picks += list(others)
    if winner is None and picks:
        winner = min((p for p in picks if p.preferred), key=lambda p: p.price).store
    return ItemInfo(pid, name, winner, None if edge is None else D(edge), sns, picks)


def line(it, store, qty=1, added=0):
    return Line(it, it.preferred_at(store), qty, added_qty=added)


def test_subtotals_and_empty_store_is_not_short():
    a = item(1, "A", amazon="10.00", walmart="11.00")
    lines = [line(a, "amazon")]
    assert subtotals(lines) == {"amazon": D("10.00"), "walmart": 0}
    assert shortfalls(lines, S.minimums) == {"amazon": D("15.00")}  # no Walmart order: no minimum


def test_both_clear_needs_nothing():
    a = item(1, "A", amazon="30.00", walmart="31.00", edge="0.005")
    w = item(2, "W", amazon="41.00", walmart="40.00", edge="0.005")
    r = plan_filler([a, w], [line(a, "amazon"), line(w, "walmart")], S.minimums, S.filler, S.cashback)
    assert not r.needed and r.moves == [] and r.extras == []


def test_one_store_short_moves_a_near_tie_item():
    # Amazon $20 (short $5); Walmart $50 with a near-tie $8 item that Amazon also sells.
    a = item(1, "A", amazon="20.00", walmart="21.00", edge="0.02")
    w1 = item(2, "W1", amazon="40.00", walmart="42.00", winner="walmart", edge="0.005")
    w2 = item(3, "Near tie", amazon="8.25", walmart="8.00", winner="walmart", edge="0.005")
    lines = [line(a, "amazon"), line(w1, "walmart"), line(w2, "walmart")]
    r = plan_filler([a, w1, w2], lines, S.minimums, S.filler, S.cashback)
    assert r.short == {"amazon": D("5.00")}
    [m] = r.moves
    assert m.product_id == 3 and m.to_pick.store == "amazon" and m.to_qty == 1
    # Extra cost after cashback: 8.25 * 0.95 - 8.00 * 0.97375 (about 5 cents)
    assert m.extra_cost == D("8.25") * D("0.95") - D("8.00") * D("0.97375") > 0
    assert r.extras == []  # the move clears the minimum


def test_move_may_not_push_the_giving_store_below_its_minimum():
    a = item(1, "A", amazon="20.00", walmart="21.00", edge="0.02")
    w = item(2, "Near tie", amazon="10.10", walmart="10.00", winner="walmart", edge="0.005")
    w2 = item(3, "W2", amazon="30.00", walmart="28.00", winner="walmart", edge="0.05")
    # Walmart $38: moving the $10 item would leave $28 < $35.
    lines = [line(a, "amazon"), line(w, "walmart"), line(w2, "walmart")]
    r = plan_filler([a, w, w2], lines, S.minimums, S.filler, S.cashback)
    assert r.short == {"amazon": D("5.00")} and r.moves == []
    assert r.extras  # suggestions instead


def test_no_possible_moves_when_edges_are_above_the_tolerance():
    a = item(1, "A", amazon="20.00", walmart="21.00", edge="0.02")
    w = item(2, "W", amazon="11.00", walmart="10.00", winner="walmart", edge="0.08")
    w2 = item(3, "W2", amazon="40.00", walmart="39.00", winner="walmart", edge="0.03")
    lines = [line(a, "amazon"), line(w, "walmart"), line(w2, "walmart")]
    r = plan_filler([a, w, w2], lines, S.minimums, S.filler, S.cashback)
    assert r.moves == []


def test_cheapest_move_set_wins_then_fewest_moves():
    w_big = item(10, "W big", amazon="60.00", walmart="59.00", winner="walmart", edge="0.01")
    # Walmart winners: cheaper after cashback (3.00 * 0.97375 < 3.08 * 0.95).
    cheap1 = item(11, "Cheap 1", amazon="3.08", walmart="3.00", winner="walmart", edge="0.002")
    cheap2 = item(12, "Cheap 2", amazon="3.08", walmart="3.00", winner="walmart", edge="0.002")
    dear = item(13, "Dear", amazon="6.20", walmart="6.00", winner="walmart", edge="0.008")
    a = item(1, "A", amazon="19.50", walmart="20.00", edge="0.02")
    lines = [line(a, "amazon")] + [line(i, "walmart") for i in (w_big, cheap1, cheap2, dear)]
    cands = move_candidates(lines, "amazon", S.filler.tolerance, S.cashback)
    assert {m.product_id for m in cands} == {10, 11, 12, 13}
    # short $5.50: {cheap1, cheap2} adds $6.16 for about 1 cent; Dear alone costs about 5 cents
    r = plan_filler([a, w_big, cheap1, cheap2, dear], lines, S.minimums, S.filler, S.cashback)
    assert {m.product_id for m in r.moves} == {11, 12}


def test_best_moves_tie_on_cost_takes_fewest_moves():
    a = item(1, "A", amazon="10.00", walmart="10.00", winner="walmart", edge="0")
    b = item(2, "B", amazon="10.00", walmart="10.00", winner="walmart", edge="0")
    c = item(3, "C", amazon="20.00", walmart="20.00", winner="walmart", edge="0")
    lines = [line(x, "walmart") for x in (a, b, c)]
    cands = [m for m in move_candidates(lines, "amazon", S.filler.tolerance, S.cashback)]
    for m in cands:  # force equal extra cost for every move
        object.__setattr__(m, "extra_cost", D(0))
    chosen = best_moves(cands, D("15"), D("100"), D("35"), 4)
    assert [m.product_id for m in chosen] == [3]


def test_locked_lines_are_never_moved():
    a = item(1, "A", amazon="20.00", walmart="21.00", edge="0.02")
    w = item(2, "Near tie", amazon="8.05", walmart="8.00", winner="walmart", edge="0.005")
    w1 = item(3, "W1", amazon="40.00", walmart="42.00", winner="walmart", edge="0.005")
    lines = [line(a, "amazon"), line(w, "walmart", added=1), line(w1, "walmart", added=1)]
    assert move_candidates(lines, "amazon", S.filler.tolerance, S.cashback) == []


def test_both_short_suggests_extras_in_order():
    big = pick("amazon", "15.00", size=48, qty=1, preferred=False)
    a = item(1, "Blueberries", amazon="6.00", walmart="7.00", edge="0.10", others=[big])
    w = item(2, "Bread", amazon="4.00", walmart="3.00", winner="walmart", edge="0.20")
    tie = item(3, "Tie", amazon="5.00", walmart="5.00", winner="amazon", edge="0.0")
    win = item(4, "Amazon winner", amazon="9.00", walmart="12.00", edge="0.25")
    sns = item(5, "S&S", amazon="9.00", walmart="12.00", edge="0.25", sns=True)
    lines = [line(a, "amazon"), line(w, "walmart")]
    r = plan_filler([a, w, tie, win, sns], lines, S.minimums, S.filler, S.cashback)
    assert set(r.short) == {"amazon", "walmart"} and r.moves == []
    amazon = [e for e in r.extras if e.store == "amazon"]
    assert [e.kind for e in amazon] == ["qty", "size", "near_tie", "winner"]
    assert amazon[1].text == "Take the Amazon 48 oz Blueberries instead of the Amazon 16 oz"
    assert amazon[1].add == D("9.00")
    assert all(e.product_id != 5 for e in r.extras)  # S&S picks are never suggested
    walmart = [e for e in r.extras if e.store == "walmart"]
    assert [e.kind for e in walmart] == ["qty", "near_tie"] and walmart[1].product_id == 3


def test_extras_rank_by_smallest_overshoot():
    a = item(1, "A", amazon="20.00", walmart="22.00", edge="0.10")
    x = item(2, "Six", amazon="6.00", walmart="9.00", edge="0.30")
    y = item(3, "Twelve", amazon="12.00", walmart="19.00", edge="0.30")
    z = item(4, "Two", amazon="2.00", walmart="3.00", edge="0.30")
    r = plan_filler([a, x, y, z], [line(a, "amazon")], S.minimums, S.filler, S.cashback)
    winners = [e.name for e in r.extras if e.kind == "winner"]
    # $5 short: Six overshoots by $1, Twelve by $7, Two does not reach the minimum.
    assert winners == ["Six", "Twelve", "Two"]


def test_scaled_qty():
    assert scaled_qty(2, D(16), D(16)) == 2
    assert scaled_qty(1, D(16), D(48)) == 1
    assert scaled_qty(3, D(16), D(32)) == 2  # 1.5 rounds half up
    assert scaled_qty(2, D(48), D(16)) == 6


def test_apply_choices_moves_and_extras():
    big = pick("amazon", "15.00", size=48, preferred=False)
    a = item(1, "Blueberries", amazon="6.00", walmart="7.00", edge="0.10", others=[big])
    w = item(2, "Near tie", amazon="8.05", walmart="8.00", winner="walmart", edge="0.005")
    u = item(3, "Unapproved", amazon="9.00", walmart="12.00", edge="0.25")
    lines = [line(a, "amazon"), line(w, "walmart")]
    [m] = move_candidates(lines, "amazon", S.filler.tolerance, S.cashback)
    extra_size = f"size:1:{big.option_id}:1"
    extra_add = f"winner:3:{u.preferred_at('amazon').option_id}:1"
    final, notes = apply_choices([a, w, u], lines, {m.key}, {extra_size, extra_add}, S.cashback, S.filler.tolerance)
    by = {l.item.product_id: l for l in final}
    assert by[1].pick == big and by[1].source == "filler"
    assert by[2].pick.store == "amazon" and by[2].source == "filler"
    assert by[3].pick.store == "amazon" and by[3].qty == 1
    assert notes == []


def test_apply_choices_skips_bad_or_stale_keys():
    a = item(1, "A", amazon="6.00", walmart="7.00", edge="0.10")
    lines = [line(a, "amazon", added=1)]
    final, notes = apply_choices([a], lines, {"9:9:1"}, {"size:1:999:1", "junk", "winner:1:1:1"},
                                 S.cashback, S.filler.tolerance)
    assert final == lines
    assert len(notes) == 4


def test_qty_extra_on_a_locked_line_raises_only_the_quantity():
    a = item(1, "A", amazon="6.00", walmart="7.00", edge="0.10")
    lines = [line(a, "amazon", qty=1, added=1)]
    p = a.preferred_at("amazon")
    final, notes = apply_choices([a], lines, set(), {f"qty:1:{p.option_id}:2"}, S.cashback, S.filler.tolerance)
    assert final[0].qty == 2 and final[0].added_qty == 1 and not notes


def test_more_than_thirty_candidates_still_plans():
    a = item(1, "A", amazon="20.00", walmart="21.00", edge="0.02")
    many = [item(100 + i, f"W{i}", amazon="3.08", walmart="3.00", winner="walmart", edge="0.002") for i in range(40)]
    lines = [line(a, "amazon")] + [line(i, "walmart") for i in many]
    r = plan_filler([a, *many], lines, S.minimums, S.filler, S.cashback)
    assert len(r.moves) == 2 and sum(m.add for m in r.moves) >= Decimal(5)


def test_suggestion_details_show_prices_and_savings():
    """User feedback 2026-12-08: a suggestion must say how good a deal it is."""
    small = Pick(901, "walmart", "W16", D(16), 1, D("4.00"), True, "Walmart 16 oz", D("24.3438"), "oz")
    big = Pick(902, "walmart", "W40", D(40), 1, D("8.00"), False, "Walmart 40 oz", D("19.4750"), "oz")
    amz = Pick(903, "amazon", "A16", D(16), 1, D("4.50"), True, "Amazon 16 oz", D("26.7188"), "oz")
    berries = ItemInfo(1, "Frozen Blueberries", "walmart", D("0.09"), False, [small, big, amz])
    cheese = ItemInfo(2, "Cheese Sticks", "walmart", D("0.05"), False, [
        Pick(904, "walmart", "W48", D(48), 1, D("10.00"), True, "Walmart 48 oz", D("20.2865"), "oz"),
        Pick(905, "amazon", "A48", D(48), 1, D("11.00"), True, "Amazon 48 oz", D("21.7708"), "oz")])
    r = plan_filler([berries, cheese], [Line(berries, small, 1)], S.minimums, S.filler, S.cashback)
    size = next(e for e in r.extras if e.kind == "size")
    # 1 - 19.4750 / 24.3438 = 20%; (24.3438 - 19.4750) * 40 / 100 = $1.95
    assert size.detail == ("Walmart 40 oz $8.00 (19.48¢/oz) vs Walmart 16 oz $4.00 (24.34¢/oz): "
                           "20% cheaper per oz, saves $1.95 against the same amount as the 16 oz")
    add = next(e for e in r.extras if e.kind == "winner")
    assert add.detail == ("Walmart 48 oz $10.00 (20.29¢/oz) vs Amazon 48 oz $11.00 (21.77¢/oz): "
                          "7% cheaper per oz, saves $0.71 against Amazon for the same amount")
    qty = next(e for e in r.extras if e.kind == "qty")
    assert qty.detail.endswith("saves $0.38 on the extra one against Amazon")
