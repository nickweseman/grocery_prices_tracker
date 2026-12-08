"""Page loading and the session/challenge check shared by both adapters."""
from __future__ import annotations

import random

from arbiter.browser.challenge import detect_challenge
from arbiter.stores.base import Blocked, SignedOut, clean
from arbiter.stores.page_utils import body_text, first_text

NAV_TIMEOUT_MS = 45_000
PRICE_WAIT_MS = 15_000


def load_product_page(page, url: str, sel: dict, rng: random.Random) -> None:
    """Navigate, scroll a little like a person, and wait for the price block."""
    page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
    page.wait_for_timeout(rng.uniform(800, 1800))
    page.mouse.wheel(0, rng.randint(250, 700))
    try:
        page.wait_for_selector(", ".join(sel["wait_for"]), timeout=PRICE_WAIT_MS)
    except Exception:
        pass  # challenge or unusual page; check_page / the parser decide
    page.wait_for_timeout(rng.uniform(500, 1200))


def check_page(page, sel: dict) -> None:
    """Raise Blocked or SignedOut. Called before parsing every page."""
    patterns = sel.get("challenge", {})
    # Some checks sit deep in a full-size page (Amazon's "I am human" checkbox appears
    # ~150k characters into the page text), so look for their form as well as their text.
    for css in patterns.get("captcha_selector", []):
        if page.locator(css).count():
            raise Blocked(f"bot challenge at {page.url} ({css})")
    kind = detect_challenge(page.url, body_text(page)[:20000], patterns)
    if kind == "captcha":
        raise Blocked(f"bot challenge at {page.url}")
    if kind == "signin_wall":
        raise SignedOut(f"sign-in page at {page.url}")
    acct = (first_text(page, sel.get("account", [])) or "").lower()
    if acct and any(p.lower() in acct for p in sel.get("signed_out_text", [])):
        raise SignedOut(f"account header says {acct!r}")


def location_text(page, sel: dict) -> str | None:
    return clean(first_text(page, sel.get("location", [])))
