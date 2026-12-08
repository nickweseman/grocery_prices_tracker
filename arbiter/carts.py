"""The cart step (spec: Cart building and free-shipping filler pass, Adding to carts).

- The plan is built from the review form (approved rows, the option and quantity of each),
  run through the filler planner, confirmed by the user and saved to `cart_plans`.
- Each store gets ONE cart-add URL holding every line not yet added. The URLs add blindly
  (opening one twice doubles every item), so `cart_plans.added_qty` records what the app has
  put in the cart and a second add for the run sends only the rest.
- Walmart: the URL is opened once in the automated browser. On a bot check the store stops
  (never solved) and the results page shows the URL for the user to open in their own browser.
- Amazon: coupons are clipped on their product pages first; then one cart-add URL (with
  AssociateTag: without it the URL adds nothing, tested 2026-12-08), whose confirmation page
  has an add button. A line counts as added only when the page after the add shows it in the cart.
- No cart page is opened to verify; the subtotal is read only if the landing page shows it.
  Nothing ever goes past the cart page.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Callable
from urllib.parse import urlencode

from sqlalchemy import select
from sqlalchemy.orm import Session

from arbiter.config import Settings
from arbiter.db.models import CartPlan, Evaluation, Observation, Option, Product, Run, utcnow
from arbiter.evaluate import cart_unit
from arbiter.filler import STORES, ItemInfo, Line, Pick, subtotals
from arbiter.review import UNIT_LABEL, cart_price, product_url
from arbiter.runlog import RunLog

WALMART_CART_ADD = "https://www.walmart.com/sc/cart/addToCart"
CART_URLS = {"amazon": "https://www.amazon.com/gp/cart/view.html", "walmart": "https://www.walmart.com/cart"}
MAX_QTY = 99


# ---- the run's items ----------------------------------------------------------------

def _label(option: Option) -> str:
    return f"{option.store.title()} {option.size.normalize():f} {UNIT_LABEL[option.product.size_unit]}"


def run_items(session: Session, run: Run, settings: Settings) -> list[ItemInfo]:
    """Every item read in the run, with each option that has a cart price in it.

    Options already in the run's plan stay buyable even if deactivated since."""
    planned = set(session.scalars(select(CartPlan.option_id).where(CartPlan.run_id == run.id)))
    evals = {e.product_id: e for e in session.scalars(select(Evaluation).where(Evaluation.run_id == run.id))}
    obs: dict[int, Observation] = {}
    products: dict[int, Product] = {}
    for o, opt in session.execute(
        select(Observation, Option).join(Option, Option.id == Observation.option_id)
        .where(Observation.run_id == run.id).order_by(Observation.id)
    ):
        obs.setdefault(o.option_id, o)
        products.setdefault(opt.product_id, opt.product)
    out: list[ItemInfo] = []
    for pid in sorted(products):
        product = products[pid]
        ev = evals.get(pid)
        info = ItemInfo(pid, product.name, ev.winner if ev else None, ev.edge_pct if ev else None,
                        bool(ev and ev.winner == "amazon" and ev.winner_channel == "sns"))
        for opt in product.options:
            if not opt.active and opt.id not in planned:
                continue
            ob = obs.get(opt.id)
            price = cart_price(opt, ob)
            unit = cart_unit(opt, ob, settings, product.size_unit)
            if price is None or unit is None:
                continue
            info.picks.append(Pick(opt.id, opt.store, opt.listing_id, opt.size, opt.qty, price,
                                   opt.role == "preferred" and opt.active, _label(opt), unit,
                                   UNIT_LABEL[product.size_unit]))
        out.append(info)
    return out


# ---- the plan -----------------------------------------------------------------------

def plan_rows(session: Session, run_id: int) -> list[CartPlan]:
    return list(session.scalars(select(CartPlan).where(CartPlan.run_id == run_id).order_by(CartPlan.option_id)))


def added_rows(session: Session, run_id: int) -> dict[int, CartPlan]:
    """Rows the app already put in a cart, by product id."""
    out: dict[int, CartPlan] = {}
    for row in plan_rows(session, run_id):
        if row.added_qty > 0:
            out[session.get(Option, row.option_id).product_id] = row
    return out


def _qty(value, default: int) -> int:
    try:
        q = int(value)
    except (TypeError, ValueError):
        return default
    return q if 1 <= q <= MAX_QTY else default


def plan_from_form(items: list[ItemInfo], approve: set[int], options: dict[int, str], qtys: dict[int, str],
                   added: dict[int, CartPlan]) -> tuple[list[Line], list[str]]:
    """The approved lines from the review form.

    An item already in a cart from this run keeps its option; its quantity can only rise."""
    lines: list[Line] = []
    notes: list[str] = []
    for item in items:
        row = added.get(item.product_id)
        if row is not None:
            pick = item.pick(row.option_id)
            if pick is None:
                notes.append(f"{item.name}: its listing in the cart has no price in this run; left as it is")
                continue
            qty = row.added_qty
            if item.product_id in approve:
                asked = options.get(item.product_id)
                if asked and str(asked) != str(row.option_id):
                    notes.append(f"{item.name} is already in the {pick.store.title()} cart as {pick.label}; "
                                 "the size or store was not changed (remove it from the cart by hand first)")
                qty = max(qty, _qty(qtys.get(item.product_id), row.added_qty))
            elif row.added_qty:
                notes.append(f"{item.name} was unticked but is already in the {pick.store.title()} cart "
                             f"(qty {row.added_qty}); remove it there by hand if you do not want it")
            lines.append(Line(item, pick, qty, row.source, row.added_qty))
            continue
        if item.product_id not in approve:
            continue
        if item.sns:
            notes.append(f"{item.name} is a Subscribe & Save pick and is never added to the cart")
            continue
        raw = options.get(item.product_id)
        try:
            pick = item.pick(int(raw)) if raw else None
        except ValueError:
            pick = None
        if pick is None:
            notes.append(f"{item.name}: the chosen listing has no price in this run; not added")
            continue
        lines.append(Line(item, pick, _qty(qtys.get(item.product_id), pick.qty)))
    return lines, notes


def save_plan(session: Session, run_id: int, lines: list[Line]) -> list[str]:
    """Write the confirmed plan. Lines not added yet are replaced; added ones are kept."""
    notes: list[str] = []
    existing = {r.option_id: r for r in plan_rows(session, run_id)}
    keep: set[int] = set()
    for line in lines:
        oid = line.pick.option_id
        row = existing.get(oid)
        if row is None:
            session.add(CartPlan(run_id=run_id, option_id=oid, store=line.store, qty=line.qty, source=line.source,
                                 added_qty=0))
        else:
            row.qty = max(line.qty, row.added_qty)
            if row.added_qty == 0:
                row.source = line.source
            row.error = None
        keep.add(oid)
    for oid, row in existing.items():
        if oid in keep:
            continue
        if row.added_qty == 0:
            session.delete(row)
        else:
            notes.append(f"option {oid} stays in the plan: it is already in the cart")
    session.commit()
    return notes


@dataclass(frozen=True)
class Pending:
    """What still has to go in a cart for one plan line."""

    option_id: int
    store: str
    listing_id: str
    qty: int  # to add now
    name: str
    label: str


def pending_from_lines(lines: list[Line]) -> dict[str, list[Pending]]:
    out: dict[str, list[Pending]] = {s: [] for s in STORES}
    for line in sorted(lines, key=lambda x: x.item.name.lower()):
        q = line.qty - line.added_qty
        if q > 0:
            out[line.store].append(Pending(line.pick.option_id, line.store, line.pick.listing_id, q,
                                           line.item.name, line.pick.label))
    return out


def pending_key(lines: list[Pending]) -> str:
    """Names exactly what is pending at a store, so "mark added" acts only on the lines shown."""
    return ",".join(f"{p.option_id}_{p.qty}" for p in sorted(lines, key=lambda x: x.option_id))


def pending(session: Session, run_id: int) -> dict[str, list[Pending]]:
    out: dict[str, list[Pending]] = {s: [] for s in STORES}
    rows = []
    for row in plan_rows(session, run_id):
        opt = session.get(Option, row.option_id)
        if row.qty > row.added_qty:
            rows.append(Pending(opt.id, opt.store, opt.listing_id, row.qty - row.added_qty, opt.product.name,
                                _label(opt)))
    for p in sorted(rows, key=lambda x: x.name.lower()):
        out[p.store].append(p)
    return out


def walmart_url(lines: list[Pending], base: str = WALMART_CART_ADD) -> str | None:
    """`.../sc/cart/addToCart?items=672666564,10543665_2`: `_<qty>` only above 1."""
    if not lines:
        return None
    items = ",".join(p.listing_id + (f"_{p.qty}" if p.qty > 1 else "") for p in lines)
    return f"{base}?items={items}"


AMAZON_CART_ADD = "https://www.amazon.com/gp/aws/cart/add.html"
# Found by the user 2026-12-08: without AssociateTag the confirmation page adds nothing.
# YOUR_TAG is a placeholder (credits nobody); Amazon only needs the parameter present.
AMAZON_CART_PARAMS = {"AssociateTag": "YOUR_TAG"}


def amazon_url(lines: list[Pending], base: str = AMAZON_CART_ADD, extra: dict | None = None) -> str | None:
    """`.../gp/aws/cart/add.html?AssociateTag=YOUR_TAG&ASIN.1=<asin>&Quantity.1=<n>&ASIN.2=...`."""
    if not lines:
        return None
    params: list[tuple[str, str]] = list((AMAZON_CART_PARAMS if extra is None else extra).items())
    for i, p in enumerate(lines, 1):
        params += [(f"ASIN.{i}", p.listing_id), (f"Quantity.{i}", str(p.qty))]
    return f"{base}?{urlencode(params)}"


def cart_urls(pend: dict[str, list[Pending]], selectors: dict | None = None) -> dict[str, str | None]:
    sel = selectors or {}
    return {
        "walmart": walmart_url(pend["walmart"], sel.get("walmart", {}).get("cart_add_url", WALMART_CART_ADD)),
        "amazon": amazon_url(pend["amazon"], sel.get("amazon", {}).get("cart_add_url", AMAZON_CART_ADD),
                             sel.get("amazon", {}).get("cart_add_params", AMAZON_CART_PARAMS)),
    }


def mark_added(session: Session, run_id: int, adds: list[tuple[int, int]]) -> int:
    """Record that these (option id, quantity) went in the cart. Never beyond the planned
    quantity, so marking the same lines twice does not count them twice."""
    n = 0
    for option_id, q in adds:
        row = session.get(CartPlan, (run_id, option_id))
        if row is None or q <= 0:
            continue
        new = min(row.qty, row.added_qty + q)
        if new > row.added_qty:
            row.added_qty = new
            row.added_ok = True
            row.added_at = utcnow()
            row.error = None
            n += 1
    session.commit()
    return n


def set_error(session: Session, run_id: int, lines: list[Pending], error: str) -> None:
    for p in lines:
        row = session.get(CartPlan, (run_id, p.option_id))
        if row is not None:
            row.error = error[:300]
    session.commit()


def plan_lines(session: Session, run: Run, settings: Settings) -> list[Line]:
    """The saved plan as filler lines (for subtotals and shortfalls)."""
    items = {i.product_id: i for i in run_items(session, run, settings)}
    out: list[Line] = []
    for row in plan_rows(session, run.id):
        opt = session.get(Option, row.option_id)
        item = items.get(opt.product_id)
        pick = item.pick(opt.id) if item else None
        if pick is not None:
            out.append(Line(item, pick, row.qty, row.source, row.added_qty))
    return out


def shortfall_messages(lines: list[Line], settings: Settings) -> list[str]:
    from arbiter.filler import shortfalls

    return [f"{store.title()} cart is ${amt:.2f} short of ${getattr(settings.minimums, store):.2f}"
            for store, amt in shortfalls(lines, settings.minimums).items()]


# ---- browser ------------------------------------------------------------------------

@dataclass
class StoreAdd:
    store: str
    url: str | None
    status: str = "nothing"  # nothing | dry_run | added | partial | blocked | signed_out | failed
    message: str | None = None
    subtotal: Decimal | None = None
    added: list[tuple[int, int]] = field(default_factory=list)
    coupons: dict[int, str] = field(default_factory=dict)  # option id -> clipped | already clipped | not found | failed


def open_url(page, url: str, rng: random.Random) -> None:
    from arbiter.stores.common import NAV_TIMEOUT_MS

    page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
    try:
        page.wait_for_load_state("load", timeout=15_000)
    except Exception:
        pass
    page.wait_for_timeout(rng.uniform(1500, 3000))


def read_subtotal(page, sel: dict) -> Decimal | None:
    from arbiter.stores.page_utils import first_money

    try:
        return first_money(page, sel.get("cart_subtotal", []))
    except Exception:
        return None


def _stopped(res: StoreAdd, e: Exception) -> StoreAdd:
    from arbiter.stores.base import Blocked, SignedOut

    if isinstance(e, Blocked):
        res.status, res.message = "blocked", f"bot check (not solved): {e}"
    elif isinstance(e, SignedOut):
        res.status, res.message = "signed_out", f"signed out: {e}"
    else:
        res.status, res.message = "failed", f"{type(e).__name__}: {e}"[:300]
    return res


def page_says(page, phrases: list[str]) -> str | None:
    """The first of these phrases the page's text contains (case-insensitive), or None."""
    from arbiter.stores.page_utils import body_text

    text = " ".join(body_text(page).lower().split())
    return next((ph for ph in phrases if ph.lower() in text), None)


def add_walmart(page, sel: dict, lines: list[Pending], pacer, rng: random.Random) -> StoreAdd:
    """Open the one Walmart cart-add URL. Any problem: nothing is marked added."""
    from arbiter.stores.common import check_page

    res = StoreAdd("walmart", walmart_url(lines, sel.get("cart_add_url", WALMART_CART_ADD)))
    if not lines:
        return res
    try:
        pacer.before_page()
        open_url(page, res.url, rng)
        outcome, detail = wait_walmart_result(page, sel)
    except Exception as e:
        return _stopped(res, e)
    if outcome == "failed":
        res.status, res.message = "failed", f"Walmart said: {detail!r}; nothing was added by the app"
    elif outcome == "unknown":
        res.status, res.message = "failed", (f"Walmart's page did not show the cart within {WALMART_WAIT_S} seconds, "
                                             "so nothing was marked added. Open the URL yourself, then mark the items added")
    else:
        res.status = "added"
        res.added = [(p.option_id, p.qty) for p in lines]
        res.subtotal = detail
    return res


WALMART_WAIT_S = 30


def wait_walmart_result(page, sel: dict, seconds: int = WALMART_WAIT_S) -> tuple[str, object]:
    """Walmart's cart-add page loads first and adds the items in the background, then shows the
    cart or an "Unable to add to Cart" dialog (live 2026-12-08: read too early, a blank loading
    page was taken as added). Polls until one of them shows:
    ("added", subtotal or None) when the cart page or a cart subtotal shows,
    ("failed", phrase) on a failure message, ("unknown", None) when neither shows in time.
    A bot check raises, as everywhere."""
    from arbiter.stores.common import check_page

    cart = sel.get("cart_url", "https://www.walmart.com/cart").split("?")[0].rstrip("/")
    for _ in range(seconds):
        check_page(page, sel)
        failed = page_says(page, sel.get("cart_add_failed_text", []))
        if failed:
            return "failed", failed
        subtotal = read_subtotal(page, sel)
        url = (page.url or "").split("?")[0].rstrip("/")
        if subtotal is not None or (url == cart and "addtocart" not in url.lower()):
            return "added", subtotal
        page.wait_for_timeout(1000)
    return "unknown", None


def clip_coupon(page, sel: dict, rng: random.Random) -> str:
    """Clip an Amazon coupon on the product page already open. Returns what happened."""
    from arbiter.stores.page_utils import first_match

    box = first_match(page, sel.get("coupon_clip", []))
    if box is None:
        return "not found"
    try:
        if box.get_attribute("type") == "checkbox" and box.is_checked():
            return "already clipped"
    except Exception:
        pass
    box.click()
    page.wait_for_timeout(rng.uniform(1200, 2200))
    return "clipped"


def in_cart(page, sel: dict, asin: str) -> bool:
    """The page shows this ASIN as an active cart item (not saved for later or a recommendation)."""
    for css in sel.get("cart_item", []):
        try:
            if page.locator(css.format(asin=asin)).count():
                return True
        except Exception:
            continue
    return False


def add_amazon(page, sel: dict, lines: list[Pending], coupon_options: set[int], pacer,
               rng: random.Random, log: RunLog) -> StoreAdd:
    """Clip coupons on their product pages, then open the one cart-add URL and click its add button.

    A line counts as added only when the page after the add shows it in the cart (2026-12-08:
    the URL without AssociateTag showed the button but added nothing). A bot check or sign-out
    stops Amazon; the results page then shows the URL for the user to open."""
    from arbiter.stores.base import Blocked, SignedOut
    from arbiter.stores.common import check_page, load_product_page
    from arbiter.stores.page_utils import first_match

    res = StoreAdd("amazon", amazon_url(lines, sel.get("cart_add_url", AMAZON_CART_ADD),
                                        sel.get("cart_add_params", AMAZON_CART_PARAMS)))
    if not lines:
        return res
    try:
        for p in lines:
            if p.option_id not in coupon_options:
                continue
            pacer.before_page()
            load_product_page(page, sel["product_url"].format(asin=p.listing_id), sel, rng)
            check_page(page, sel)
            try:
                res.coupons[p.option_id] = clip_coupon(page, sel, rng)
            except (Blocked, SignedOut):
                raise
            except Exception as e:
                res.coupons[p.option_id] = f"failed: {type(e).__name__}"
            log.event("cart_coupon", store="amazon", option_id=p.option_id, result=res.coupons[p.option_id])

        pacer.before_page()
        open_url(page, res.url, rng)
        check_page(page, sel)
        button = first_match(page, sel.get("cart_add_confirm", []))
        if button is None:
            res.status, res.message = "failed", "the cart-add page had no add button"
            return res
        unavailable = unavailable_names(page, sel, lines)
        button.click()
        try:
            page.wait_for_load_state("domcontentloaded", timeout=30_000)
        except Exception:
            pass
        page.wait_for_timeout(rng.uniform(1500, 3000))
        check_page(page, sel)
        res.subtotal = read_subtotal(page, sel)
        missing = []
        for p in lines:
            if in_cart(page, sel, p.listing_id):
                res.added.append((p.option_id, p.qty))
            else:
                missing.append(p.name)
        if not missing:
            res.status = "added"
        else:
            res.status = "partial" if res.added else "failed"
            gone = [n for n in missing if n in unavailable]
            unseen = [n for n in missing if n not in unavailable]
            parts = []
            if gone:
                parts.append("Amazon said currently unavailable: " + ", ".join(gone))
            if unseen:
                parts.append("not seen in the cart after clicking add: " + ", ".join(unseen)
                             + ". Check the cart; mark them added only if they are there")
            res.message = "; ".join(parts)
        return res
    except Exception as e:
        return _stopped(res, e)


def unavailable_names(page, sel: dict, lines: list[Pending]) -> set[str]:
    """Plan lines the confirmation page lists as unavailable (matched on the page's text after
    the "currently unavailable" heading, by each item's ASIN-page title words)."""
    from arbiter.stores.page_utils import body_text

    marker = sel.get("cart_add_unavailable_text", "currently unavailable")
    try:
        text = body_text(page)
    except Exception:
        return set()
    i = text.lower().find(marker)
    if i < 0:
        return set()
    tail = " ".join(text[i:i + 300].lower().split())  # the list only, not the carousels below
    out = set()
    for p in lines:
        words = [w for w in p.name.lower().replace(",", " ").split() if len(w) > 2 and w.isalpha()]
        if words and sum(w in tail for w in words) >= max(1, (len(words) + 1) // 2):
            out.add(p.name)
    return out


def run_cart_step(session: Session, run: Run, settings: Settings, selectors: dict, *, stores=STORES,
                  dry_run: bool = False, log: RunLog | None = None, headless: bool | None = None,
                  browser: Callable | None = None, debug_dir=None) -> list[StoreAdd]:
    """Add the run's pending plan lines to the carts. Caller holds the RunLock (unless dry run)."""
    from arbiter.browser.pacing import Pacer

    log = log or RunLog(None)
    pend = pending(session, run.id)
    urls = cart_urls(pend, selectors)
    lines = plan_lines(session, run, settings)
    log.event("cart_started", run_id=run.id, dry_run=dry_run,
              subtotals={s: str(v) for s, v in subtotals(lines).items()})
    for msg in shortfall_messages(lines, settings):
        log.event("cart_short", message=msg)
    results: list[StoreAdd] = []
    todo = [s for s in ("walmart", "amazon") if s in stores]
    for s in todo:
        if pend[s]:
            # A dry run logs its URLs under another name: the results page shows "cart_url" as opened.
            log.event("cart_dry_url" if dry_run else "cart_url", store=s, url=urls[s],
                      lines=[[p.option_id, p.qty] for p in pend[s]])
    if dry_run or not any(pend[s] for s in todo):
        for s in todo:
            results.append(StoreAdd(s, urls[s], "dry_run" if dry_run and pend[s] else "nothing"))
        log.event("cart_finished", dry_run=dry_run)
        return results

    coupon_options = clip_options(session, run.id, pend["amazon"])

    if browser is None:
        from arbiter.browser.profile import open_profile

        def browser():
            return open_profile(settings.browser, headless=headless)

    rng = random.Random()
    with browser() as ctx:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        for s in todo:
            if not pend[s]:
                results.append(StoreAdd(s, None))
                continue
            pacer = Pacer(settings.browser, rng)
            if s == "walmart":
                r = add_walmart(page, selectors["walmart"], pend[s], pacer, rng)
            else:
                r = add_amazon(page, selectors["amazon"], pend[s], coupon_options, pacer, rng, log)
            if debug_dir is not None:
                # The page each store ended on (screenshot + HTML), for checking the result and selectors.
                from arbiter.pricecheck import DebugSaver
                DebugSaver(debug_dir).save(page, f"cart-{s}-{r.status}")
            if r.added:
                mark_added(session, run.id, r.added)
            added_ids = {oid for oid, _ in r.added}
            failed = [p for p in pend[s] if p.option_id not in added_ids]
            if failed and r.message:
                set_error(session, run.id, failed, r.message)
            log.event(f"cart_{r.status}", store=s, url=r.url, added=r.added, message=r.message,
                      subtotal=r.subtotal, coupons=r.coupons)
            results.append(r)
    log.event("cart_finished", dry_run=False)
    return results


# ---- results ------------------------------------------------------------------------

@dataclass
class PlanView:
    """One saved plan line for the results page."""

    name: str
    product_id: int
    label: str
    url: str
    qty: int
    added_qty: int
    source: str
    error: str | None
    price: Decimal | None


@dataclass
class StoreView:
    store: str
    lines: list[PlanView]
    subtotal: Decimal
    minimum: Decimal
    pending_url: str | None  # Walmart: the cart-add URL for what is not in the cart yet
    pending_key: str  # the pending lines, for "mark added"
    pending_lines: list[Pending]
    last_url: str | None  # the last URL the app opened (or tried)
    last_status: str | None  # added | partial | blocked | signed_out | failed | dry_run
    last_message: str | None
    read_subtotal: str | None
    cart_url: str
    coupons: dict[str, str] = field(default_factory=dict)  # item name -> result
    clip: list[Pending] = field(default_factory=list)  # Amazon: coupons to clip before opening the URL

    @property
    def short(self) -> Decimal | None:
        if not self.lines or self.subtotal >= self.minimum:
            return None
        return self.minimum - self.subtotal

    @property
    def pending_count(self) -> int:
        return sum(1 for line in self.lines if line.qty > line.added_qty)


def clip_options(session: Session, run_id: int, lines: list[Pending]) -> set[int]:
    """Amazon lines whose coupon must be clipped on the product page before adding (not
    Subscribe & Save-only coupons)."""
    out: set[int] = set()
    for p in lines:
        ob = session.scalars(select(Observation).where(Observation.run_id == run_id, Observation.option_id == p.option_id)
                             .order_by(Observation.id).limit(1)).first()
        if ob is not None and ob.coupon_type in ("pct", "amount") and ob.coupon_applies_to_cart is not False:
            out.add(p.option_id)
    return out


def results_view(session: Session, run: Run, settings: Settings, selectors: dict, events: list[dict]) -> list[StoreView]:
    pend = pending(session, run.id)
    urls = cart_urls(pend, selectors)
    lines = plan_lines(session, run, settings)
    sub = subtotals(lines)
    prices = {(line.pick.option_id): line.pick.price for line in lines}
    last: dict[str, dict] = {}
    last_url: dict[str, str] = {}
    coupons: dict[str, dict[str, str]] = {s: {} for s in STORES}
    names: dict[int, str] = {}
    for e in events:
        ev = e.get("event", "")
        store = e.get("store")
        if ev == "cart_url" and store and e.get("url"):
            last_url[store] = e["url"]
        elif ev.startswith("cart_") and ev[5:] in ("added", "partial", "blocked", "signed_out", "failed") and store:
            last[store] = e
        elif ev == "cart_coupon" and store:
            oid = e.get("option_id")
            if oid not in names:
                o = session.get(Option, oid)
                names[oid] = o.product.name if o else f"option {oid}"
            coupons[store][names[oid]] = e.get("result", "")
    out: list[StoreView] = []
    for s in ("walmart", "amazon"):
        views: list[PlanView] = []
        for row in plan_rows(session, run.id):
            if row.store != s:
                continue
            opt = session.get(Option, row.option_id)
            views.append(PlanView(opt.product.name, opt.product_id, _label(opt), product_url(selectors, opt),
                                  row.qty, row.added_qty, row.source, row.error, prices.get(opt.id)))
        views.sort(key=lambda v: v.name.lower())
        le = last.get(s, {})
        out.append(StoreView(
            s, views, sub[s], getattr(settings.minimums, s), urls[s], pending_key(pend[s]), pend[s], last_url.get(s),
            le.get("event", "")[5:] or None, le.get("message"), le.get("subtotal"),
            selectors.get(s, {}).get("cart_url", CART_URLS[s]), coupons[s],
            [p for p in pend[s] if p.option_id in clip_options(session, run.id, pend[s])] if s == "amazon" else [],
        ))
    return out
