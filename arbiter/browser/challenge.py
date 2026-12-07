"""Detect bot challenges and sign-in walls from a page's URL and visible text.

Patterns come from selectors.yaml so they can be fixed without code changes.
A detected challenge is never solved: the caller stops that store.
"""
from __future__ import annotations

from typing import Literal

ChallengeKind = Literal["captcha", "signin_wall"]


def detect_challenge(url: str, text: str, patterns: dict) -> ChallengeKind | None:
    """Return the kind of challenge shown, or None for a normal page.

    `patterns` has keys captcha_url, captcha_text, signin_url, signin_text: lists of
    case-insensitive substrings.
    """
    u = (url or "").lower()
    t = (text or "").lower()
    if any(p.lower() in u for p in patterns.get("captcha_url", [])):
        return "captcha"
    if any(p.lower() in t for p in patterns.get("captcha_text", [])):
        return "captcha"
    if any(p.lower() in u for p in patterns.get("signin_url", [])):
        return "signin_wall"
    if any(p.lower() in t for p in patterns.get("signin_text", [])):
        return "signin_wall"
    return None
