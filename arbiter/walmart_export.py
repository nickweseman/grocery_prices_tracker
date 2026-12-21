"""Staged automated export of the user's Walmart List to the Downloads / export folder.

Walmart's bot check (`#px-captcha`) blocks Playwright when a single browser session
paginates past page 1 of a multi-page list, whereas loading ONE page per session
succeeds. This module collects at most one page per invocation (spaced out by Windows
Task Scheduler), keeps today's collected pages in `data/walmart-export-state.json`,
and once every page is collected writes `Walmart-List-YYYY-MM-DD_HH-MM-SS.tsv`
atomically into `export_folder(settings)` so `ExportWatcher` picks it up automatically.

No stealth or anti-detection: a bot check or sign-out stops immediately, saves debug
HTML under `data/debug/walmart-export/<YYYYMMDD>/`, and leaves that page uncollected
for the next scheduled slot to retry.
"""
from __future__ import annotations

import json
import math
import os
import random
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from arbiter.config import Settings
from arbiter.exports import export_folder
from arbiter.stores.base import Blocked, SignedOut
from arbiter.stores.common import check_page
from arbiter.stores.walmart_list import NAV_TIMEOUT_MS, parse_walmart_list

OK = "ok"
STAGED = "staged"
ALREADY_DONE = "already_done"
BLOCKED = "blocked"
SIGNED_OUT = "signed_out"
ERROR = "error"

DEFAULT_PER_PAGE = 20
STATE_FILENAME = "walmart-export-state.json"
HEADER = ("Walmart ID", "Product Name", "Price", "Stock Status", "Walmart Cash")


@dataclass
class WalmartExportResult:
    status: str  # ok, staged, already_done, blocked, signed_out, error
    path: Path | None = None
    page_read: int | None = None
    pages_done: int = 0
    total_pages: int | None = None
    item_count: int = 0
    missing_price: int = 0
    out_of_stock: int = 0
    walmart_cash_count: int = 0
    detail: str | None = None


def page_url(base_url: str, page_num: int) -> str:
    """Return `base_url` for page 1, or with `?page=<page_num>` for pages 2+."""
    if page_num <= 1:
        return base_url
    parts = urlsplit(base_url)
    params = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "page"]
    params.append(("page", str(page_num)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(params), parts.fragment))


def format_tsv(items: list[dict[str, str]]) -> str:
    """Format collected items into the exact TSV layout `walmart_file.py` expects."""
    def cell(value: str | None) -> str:
        text = str(value or "").replace("\t", " ").replace("\r", " ").replace("\n", " ").strip()
        return text or "—"

    rows = [list(HEADER)]
    for item in items:
        rows.append([
            str(item.get("id", "")).replace("\t", " ").strip(),
            cell(item.get("name")),
            cell(item.get("price")),
            cell(item.get("stock")),
            cell(item.get("cash")),
        ])
    return "\r\n".join("\t".join(row) for row in rows)


def _state_path(data_dir: Path) -> Path:
    return Path(data_dir) / STATE_FILENAME


def _empty_state(day: str, list_url: str) -> dict:
    return {
        "date": day,
        "list_url": list_url,
        "total_items": None,
        "per_page": DEFAULT_PER_PAGE,
        "total_pages": None,
        "pages": {},
        "exported_path": None,
    }


def _load_state(data_dir: Path, day: str, list_url: str, *, reset: bool = False) -> dict:
    if reset:
        return _empty_state(day, list_url)
    path = _state_path(data_dir)
    if not path.is_file():
        return _empty_state(day, list_url)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _empty_state(day, list_url)
    if not isinstance(data, dict) or data.get("date") != day or data.get("list_url") != list_url:
        return _empty_state(day, list_url)
    if not isinstance(data.get("pages"), dict):
        data["pages"] = {}
    return data


def _write_atomic(out_dir: Path, filename: str, content: str, *, prefix: str = ".walmart-export-") -> Path:
    """Write via a dot-prefixed temp file so `ExportWatcher` never reads a partial file."""
    out_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=out_dir)
    dest = out_dir / filename
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(content)
        os.replace(tmp, dest)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return dest


def _save_state(data_dir: Path, state: dict) -> None:
    _write_atomic(Path(data_dir), STATE_FILENAME, json.dumps(state, indent=2), prefix=".walmart-state-")


def _save_debug_page(page, data_dir: Path, page_num: int, state: str, now: datetime) -> None:
    """Save the page HTML on failure/block/sign-out: data/debug/walmart-export/<YYYYMMDD>/ (kept 14 days)."""
    try:
        folder = Path(data_dir) / "debug" / "walmart-export" / f"{now:%Y%m%d}"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{now:%H%M}-p{page_num}-{state}.html").write_text(page.content(), encoding="utf-8")
    except Exception:
        pass


def _load_list_page(page, url: str, rng: random.Random) -> None:
    page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
    page.wait_for_timeout(rng.uniform(2500, 4000))


def _rendered_page_number(page) -> int | None:
    try:
        loc = page.locator('a[aria-current="page"]')
        if loc.count() > 0:
            text = (loc.first.text_content() or "").strip()
            if text.isdigit():
                return int(text)
    except Exception:
        pass
    return None


def _items_from_read(read) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for item_id, offer in read.offers.items():
        price = f"${offer.list_price:.2f}" if offer.list_price is not None else "PRICE NOT FOUND"
        stock = "In Stock" if offer.available else "Out of stock"
        cash = f"${offer.walmart_cash:.2f}" if offer.walmart_cash is not None else "—"
        items.append({
            "id": item_id,
            "name": offer.title or read.names.get(item_id, "") or "",
            "price": price,
            "stock": stock,
            "cash": cash,
        })
    return items


def _next_page_to_fetch(state: dict) -> int:
    pages = state.get("pages") or {}
    total_pages = state.get("total_pages")
    if not total_pages:
        return 1
    for p in range(1, int(total_pages) + 1):
        if str(p) not in pages:
            return p
    return int(total_pages)


def _merge_pages(state: dict) -> list[dict[str, str]]:
    pages = state.get("pages") or {}
    total_pages = int(state.get("total_pages") or 0)
    seen: set[str] = set()
    merged: list[dict[str, str]] = []
    for p in range(1, total_pages + 1):
        for item in pages.get(str(p), []):
            item_id = str(item.get("id", ""))
            if item_id and item_id not in seen:
                seen.add(item_id)
                merged.append(item)
    return merged


def export_walmart_step(
    settings: Settings,
    selectors: dict,
    data_dir: Path,
    *,
    out_dir: Path | None = None,
    page_num: int | None = None,
    reset: bool = False,
    open_browser=None,
    load_page=None,
    rng: random.Random | None = None,
    now: datetime | None = None,
) -> WalmartExportResult:
    """Read ONE page of `walmart.list_url` into today's staged state; once all pages are
    collected, write `Walmart-List-YYYY-MM-DD_HH-MM-SS.tsv` atomically into Downloads.
    Caller holds the RunLock."""
    url = settings.walmart.list_url
    if not url:
        return WalmartExportResult(ERROR, detail="walmart.list_url is not set in config.yaml")

    stamp_now = now or datetime.now()
    day = stamp_now.strftime("%Y-%m-%d")
    state = _load_state(data_dir, day, url, reset=reset)

    if state.get("exported_path") and page_num is None and not reset:
        existing = Path(state["exported_path"])
        merged = _merge_pages(state)
        return WalmartExportResult(
            status=ALREADY_DONE,
            path=existing,
            pages_done=len(state.get("pages") or {}),
            total_pages=state.get("total_pages"),
            item_count=len(merged),
            detail=f"Already exported today to {existing.name}",
        )

    target_page = page_num if page_num is not None else _next_page_to_fetch(state)
    if target_page < 1:
        return WalmartExportResult(ERROR, detail=f"Invalid page number: {target_page}")

    if open_browser is None:
        from arbiter.browser.profile import open_profile as open_browser
    if load_page is None:
        load_page = _load_list_page

    sel = selectors["walmart"]
    target_url = page_url(url, target_page)
    with open_browser(settings.browser) as ctx:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            load_page(page, target_url, rng or random.Random())
            check_page(page, sel)
            rendered = _rendered_page_number(page)
            if rendered is not None and rendered != target_page:
                _save_debug_page(page, data_dir, target_page, "wrong_page", stamp_now)
                return WalmartExportResult(
                    ERROR,
                    page_read=target_page,
                    pages_done=len(state["pages"]),
                    total_pages=state.get("total_pages"),
                    detail=f"Requested page {target_page} but Walmart rendered page {rendered}.",
                )
            read = parse_walmart_list(page, sel)
        except Blocked as e:
            _save_debug_page(page, data_dir, target_page, BLOCKED, stamp_now)
            return WalmartExportResult(
                BLOCKED,
                page_read=target_page,
                pages_done=len(state["pages"]),
                total_pages=state.get("total_pages"),
                detail=str(e),
            )
        except SignedOut as e:
            _save_debug_page(page, data_dir, target_page, SIGNED_OUT, stamp_now)
            return WalmartExportResult(
                SIGNED_OUT,
                page_read=target_page,
                pages_done=len(state["pages"]),
                total_pages=state.get("total_pages"),
                detail=str(e),
            )
        except Exception as e:
            _save_debug_page(page, data_dir, target_page, ERROR, stamp_now)
            return WalmartExportResult(
                ERROR,
                page_read=target_page,
                pages_done=len(state["pages"]),
                total_pages=state.get("total_pages"),
                detail=f"{type(e).__name__}: {e}",
            )

    items = _items_from_read(read)
    if not items:
        return WalmartExportResult(
            ERROR,
            page_read=target_page,
            pages_done=len(state["pages"]),
            total_pages=state.get("total_pages"),
            detail=f"Couldn't find any items on Walmart list page {target_page}.",
        )

    state["pages"][str(target_page)] = items
    if read.line_item_count is not None:
        state["total_items"] = read.line_item_count
        if target_page == 1 and len(items) > 0:
            state["per_page"] = len(items)
        per_page = int(state.get("per_page") or DEFAULT_PER_PAGE)
        state["total_pages"] = max(1, math.ceil(read.line_item_count / per_page))
    elif state.get("total_pages") is None:
        state["total_pages"] = max(1, target_page)

    total_pages = int(state["total_pages"])
    all_done = all(str(p) in state["pages"] for p in range(1, total_pages + 1))

    if not all_done:
        _save_state(data_dir, state)
        unique_count = len({it["id"] for p_items in state["pages"].values() for it in p_items})
        return WalmartExportResult(
            status=STAGED,
            page_read=target_page,
            pages_done=len(state["pages"]),
            total_pages=total_pages,
            item_count=unique_count,
        )

    merged = _merge_pages(state)
    dest_dir = Path(out_dir) if out_dir is not None else export_folder(settings)
    filename = f"Walmart-List-{stamp_now:%Y-%m-%d_%H-%M-%S}.tsv"
    dest = _write_atomic(dest_dir, filename, format_tsv(merged))
    state["exported_path"] = str(dest)
    _save_state(data_dir, state)

    return WalmartExportResult(
        status=OK,
        path=dest,
        page_read=target_page,
        pages_done=total_pages,
        total_pages=total_pages,
        item_count=len(merged),
        missing_price=sum(1 for it in merged if it["price"] == "PRICE NOT FOUND"),
        out_of_stock=sum(1 for it in merged if it["stock"] == "Out of stock"),
        walmart_cash_count=sum(1 for it in merged if it["cash"] != "—"),
    )
