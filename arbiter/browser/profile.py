"""The dedicated, signed-in browser profile (Playwright persistent context)."""
from __future__ import annotations

import os
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from playwright.sync_api import BrowserContext, sync_playwright

from arbiter.config import PROJECT_ROOT, Browser

VIEWPORT = {"width": 1400, "height": 900}
LOCALE = "en-US"
TIMEZONE = "America/Chicago"


def profile_path(cfg: Browser) -> Path:
    p = Path(os.path.expandvars(cfg.profile_dir))  # allows %LOCALAPPDATA%
    return p if p.is_absolute() else PROJECT_ROOT / p


def cache_path() -> Path:
    """Edge's disk cache, kept outside the project (and so outside OneDrive).

    Edge adds and evicts thousands of cache files per run; inside OneDrive that sets
    off its "Delete these items?" prompt. Sign-ins and cookies stay in the profile.
    """
    base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    return Path(base) / "arbiter" / "browser-cache"


def cache_args() -> list[str]:
    path = cache_path()
    path.mkdir(parents=True, exist_ok=True)
    return [f"--disk-cache-dir={path}"]


@contextmanager
def open_profile(cfg: Browser, headless: bool | None = None) -> Iterator[BrowserContext]:
    """Launch Edge (or Chrome) with the app's own persistent profile.

    No stealth plugins, spoofed user agents or fingerprint tricks: the profile is a
    genuine long-lived signed-in browser.
    """
    path = profile_path(cfg)
    path.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir=str(path),
            channel=cfg.channel,
            headless=cfg.headless if headless is None else headless,
            viewport=VIEWPORT,
            locale=LOCALE,
            timezone_id=TIMEZONE,
            args=cache_args(),
            chromium_sandbox=True,  # keep the browser's normal sandbox on (no --no-sandbox)
        )
        try:
            yield ctx
        finally:
            try:
                ctx.close()
            except Exception:
                pass  # user already closed the window


BROWSER_EXE = {
    "msedge": [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ],
    "chrome": [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ],
}


def browser_exe(channel: str) -> Path:
    for c in BROWSER_EXE.get(channel, []):
        if Path(c).exists():
            return Path(c)
    raise FileNotFoundError(f"could not find the {channel} browser executable")


def login(cfg: Browser, urls: list[str]) -> None:
    """Open the app's profile in a normal browser window (not under automation) so a
    person can sign in, then wait until that window is closed.

    Signing in by hand in an ordinary window means the sites see a regular browser;
    the sessions are saved in the same profile the automated runs use.
    """
    path = profile_path(cfg)
    path.mkdir(parents=True, exist_ok=True)
    exe = browser_exe(cfg.channel)
    proc = subprocess.Popen([str(exe), f"--user-data-dir={path}", *cache_args(), "--new-window", *urls])
    proc.wait()
