"""Automated export of the user's Amazon List ("Arbiter") to the Downloads / export folder.

Opens the configured `amazon.list_url` in the app's signed-in Edge profile, scrolls until Amazon's
"End of list" marker appears, extracts every item using the same rules as
`bookmarklet/export_amazon_list_bookmarklet.js`, and writes `Amazon-List-YYYY-MM-DD_HH-MM-SS.tsv`
atomically into `export_folder(settings)` so `ExportWatcher` picks it up automatically.

No stealth or anti-detection: a bot check or sign-out stops the export immediately and saves the
page under `data/debug/amazon-export/<YYYYMMDD>/` for inspection.
"""
from __future__ import annotations

import os
import random
import re
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from arbiter.config import Settings
from arbiter.exports import export_folder
from arbiter.stores.base import Blocked, SignedOut
from arbiter.stores.common import NAV_TIMEOUT_MS, PRICE_WAIT_MS, check_page

OK, BLOCKED, SIGNED_OUT, ERROR = "ok", "blocked", "signed_out", "error"

MAX_SCROLL_ROUNDS = 80
QUIET_ROUNDS_LIMIT = 6
SCROLL_PAUSE_MS = 1200

HEADER = ("ASIN", "Product Name", "Price", "Size", "Delivery", "Coupon", "Availability")
_FEE_RE = re.compile(r"\$\s*\d+(?:\.\d{2})?\s*delivery", re.I)

# Mirrors `bookmarklet/export_amazon_list_bookmarklet.js` item extraction.
EXTRACT_JS = """() => {
  const clean = (text) => (text || "").replace(/\\s+/g, " ").trim();
  const cards = [...document.querySelectorAll("li[data-itemid]")];

  function asinOf(card) {
    const params = card.getAttribute("data-reposition-action-params") || "";
    const fromParams = params.match(/ASIN:([A-Z0-9]{10})/)?.[1];
    if (fromParams) return fromParams;
    const link = card.querySelector('a[href*="/dp/"]');
    return link?.href.match(/\\/dp\\/([A-Z0-9]{10})/)?.[1] || "";
  }

  function priceOf(card) {
    const value = Number(card.getAttribute("data-price"));
    if (Number.isFinite(value) && value > 0) return `$${value.toFixed(2)}`;
    const shown = card.querySelector('[id^="itemPrice_"] .a-offscreen');
    return clean(shown?.textContent) || "";
  }

  const seen = new Set();
  const out = [];
  for (const card of cards) {
    const asin = asinOf(card);
    if (!asin || seen.has(asin)) continue;
    seen.add(asin);
    const nameLink = card.querySelector('a[id^="itemName_"]');
    const name = clean(nameLink?.getAttribute("title") || nameLink?.textContent);
    const size = clean(card.querySelector('[id="twisterText"]')?.textContent);
    const delivery = clean(
      card.querySelector(".wl-grocery-item-delivery-message, .wl-item-delivery-badge")?.textContent
    );
    const couponLink = card.querySelector('[id^="coupon-message_"]');
    const coupon = clean(couponLink?.closest("div")?.textContent);
    const cardText = (card.textContent || "").replace(/[ \\t]+/g, " ");
    const availability = clean(
      cardText.match(
        /(Currently unavailable[^\\n]*|No longer available[^\\n]*|Available from these sellers[^\\n]*|cannot be shipped[^\\n]*)/i
      )?.[1] || ""
    );
    out.push({ asin, name, price: priceOf(card), size, delivery, coupon, availability });
  }
  return out;
}"""


@dataclass
class ExportResult:
    status: str  # ok, blocked, signed_out, error
    path: Path | None = None
    item_count: int = 0
    missing_price: int = 0
    with_fee: int = 0
    unavailable: int = 0
    detail: str | None = None


def format_tsv(items: list[dict[str, str]]) -> str:
    """Format extracted list items into the exact TSV layout the bookmarklet produces."""
    def cell(value: str | None) -> str:
        text = str(value or "").replace("\t", " ").replace("\r", " ").replace("\n", " ").strip()
        return text or "—"

    rows = [list(HEADER)]
    for item in items:
        rows.append([
            str(item.get("asin", "")).replace("\t", " ").strip(),
            str(item.get("name", "")).replace("\t", " ").replace("\r", " ").replace("\n", " ").strip(),
            cell(item.get("price")),
            cell(item.get("size")),
            cell(item.get("delivery")),
            cell(item.get("coupon")),
            cell(item.get("availability")),
        ])
    return "\r\n".join("\t".join(row) for row in rows)


def _load_list_page(page, url: str, rng: random.Random) -> None:
    page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
    page.wait_for_timeout(rng.uniform(800, 1800))
    try:
        page.wait_for_selector("li[data-itemid], #endOfListMarker", timeout=PRICE_WAIT_MS)
    except Exception:
        pass  # challenge or unusual page; check_page decides
    page.wait_for_timeout(rng.uniform(500, 1200))


def _scroll_to_end(page, *, max_rounds: int = MAX_SCROLL_ROUNDS, quiet_limit: int = QUIET_ROUNDS_LIMIT,
                   pause_ms: int = SCROLL_PAUSE_MS) -> bool:
    """Scroll until Amazon's `#endOfListMarker` appears, matching the bookmarklet's loop."""
    last_count = -1
    quiet_rounds = 0
    for _ in range(max_rounds):
        if page.locator("#endOfListMarker").count() > 0:
            return True
        page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
        page.wait_for_timeout(pause_ms)
        count = page.locator("li[data-itemid]").count()
        if count == last_count:
            quiet_rounds += 1
            if quiet_rounds >= quiet_limit:
                return False
        else:
            quiet_rounds = 0
            last_count = count
    return False


def _save_debug_page(page, data_dir: Path, state: str) -> None:
    """Save the page HTML on failure/block/sign-out: data/debug/amazon-export/<YYYYMMDD>/ (kept 14 days)."""
    try:
        now = datetime.now()
        folder = Path(data_dir) / "debug" / "amazon-export" / f"{now:%Y%m%d}"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{now:%H%M}-{state}.html").write_text(page.content(), encoding="utf-8")
    except Exception:
        pass


def _write_atomic(out_dir: Path, filename: str, content: str) -> Path:
    """Write via a dot-prefixed temp file so `ExportWatcher` never reads a partial file."""
    out_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".amazon-export-", suffix=".tmp", dir=out_dir)
    dest = out_dir / filename
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(content)
        os.replace(tmp, dest)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return dest


def export_amazon_list(
    settings: Settings,
    selectors: dict,
    data_dir: Path,
    *,
    out_dir: Path | None = None,
    open_browser=None,
    load_page=None,
    rng: random.Random | None = None,
    now: datetime | None = None,
    scroll_pause_ms: int = SCROLL_PAUSE_MS,
) -> ExportResult:
    """Open `amazon.list_url`, scroll to the end, and save `Amazon-List-YYYY-MM-DD_HH-MM-SS.tsv`.
    Caller holds the RunLock."""
    url = settings.amazon.list_url
    if not url:
        return ExportResult(ERROR, detail="amazon.list_url is not set in config.yaml")
    if open_browser is None:
        from arbiter.browser.profile import open_profile as open_browser
    if load_page is None:
        load_page = _load_list_page

    sel = selectors["amazon"]
    dest_dir = Path(out_dir) if out_dir is not None else export_folder(settings)
    with open_browser(settings.browser) as ctx:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            load_page(page, url, rng or random.Random())
            check_page(page, sel)
            if not _scroll_to_end(page, pause_ms=scroll_pause_ms):
                _save_debug_page(page, data_dir, "incomplete")
                return ExportResult(ERROR, detail="The list did not finish loading (no 'End of list' marker).")
            items = page.evaluate(EXTRACT_JS)
        except Blocked as e:
            _save_debug_page(page, data_dir, BLOCKED)
            return ExportResult(BLOCKED, detail=str(e))
        except SignedOut as e:
            _save_debug_page(page, data_dir, SIGNED_OUT)
            return ExportResult(SIGNED_OUT, detail=str(e))
        except Exception as e:
            _save_debug_page(page, data_dir, ERROR)
            return ExportResult(ERROR, detail=f"{type(e).__name__}: {e}")

    if not items:
        return ExportResult(ERROR, detail="Couldn't find any items on the Amazon list page.")

    stamp = (now or datetime.now()).strftime("%Y-%m-%d_%H-%M-%S")
    filename = f"Amazon-List-{stamp}.tsv"
    path = _write_atomic(dest_dir, filename, format_tsv(items))

    return ExportResult(
        status=OK,
        path=path,
        item_count=len(items),
        missing_price=sum(1 for it in items if not it.get("price")),
        with_fee=sum(1 for it in items if _FEE_RE.search(it.get("delivery") or "")),
        unavailable=sum(1 for it in items if it.get("availability")),
    )
