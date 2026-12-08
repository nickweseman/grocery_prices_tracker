"""Windows toast notifications (Phase 5). Clicking a toast opens the review screen.

A toast is a convenience: any failure (no toast support, no desktop session) is swallowed
so it never breaks a run or the web app.
"""
from __future__ import annotations

from typing import Callable

from arbiter.config import Settings

APP_NAME = "Grocery Price Arbiter"

# (title, body, url) -> shown?  Tests and callers can pass their own.
Notifier = Callable[[str, str, str], bool]


def review_url(settings: Settings) -> str:
    return f"http://{settings.web.host}:{settings.web.port}/"


def toast(title: str, body: str, url: str) -> bool:
    try:
        from windows_toasts import Toast, WindowsToaster

        WindowsToaster(APP_NAME).show_toast(Toast(text_fields=[title, body], launch_action=url))
        return True
    except Exception:
        return False


def amazon_ready_text(blocked: int) -> tuple[str, str]:
    return (f"Amazon prices ready (Amazon blocked: {blocked})",
            "Export your Walmart list to finish today's review.")


def review_ready_text(strong_buys: int, buys: int) -> tuple[str, str]:
    return (f"Review ready: {strong_buys} Strong Buy{'s' * (strong_buys != 1)}, {buys} Buy{'s' * (buys != 1)}",
            "Both stores are in today's review.")


def signed_out_text(stores: list[str]) -> tuple[str, str]:
    names = " and ".join(s.title() for s in stores)
    return (f"{names} {'is' if len(stores) == 1 else 'are'} signed out",
            "Run `arbiter login` (or click Sign in again on the review page), then re-run.")
