"""The Settings page's side of config.yaml: every field with its default and help, form parsing,
and writing changed values back with ruamel.yaml so the file keeps its comments and layout.

Validation is the same Pydantic model that loads the file (arbiter.config.Settings).
"""
from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq

from arbiter.config import Settings, load_settings

# Sections whose values change winners, edges, tiers or size suggestions stored in evaluations:
# after changing them, past runs keep their old badges until they are evaluated again.
EVALUATION_SECTIONS = ("cashback", "tiers", "history", "sizes")
EVALUATION_SKIP = {("tiers", "preselect")}  # only decides the review's default ticks

SECTION_TITLES = {
    "cashback": "Cashback", "minimums": "Free-delivery minimums", "tiers": "Cross-store tiers",
    "history": "Historical tiers", "filler": "Free-delivery filler", "browser": "Browser",
    "schedule": "Schedule", "web": "Web app", "sanity": "Needs attention", "sizes": "Size suggestions",
    "walmart": "Walmart", "amazon": "Amazon", "slots": "Amazon delivery slots",
}

HELP: dict[tuple[str, str], str] = {
    ("cashback", "amazon"): "Card cashback at Amazon, as a fraction (0.05 = 5%).",
    ("cashback", "walmart"): "Card cashback at Walmart, as a fraction (0.02625 = 2.625%).",
    ("minimums", "amazon"): "Order subtotal for free Amazon delivery, in dollars.",
    ("minimums", "walmart"): "Order subtotal for free Walmart delivery, in dollars.",
    ("tiers", "strong_buy_edge"): "Edge at or above this is Strong Buy (0.10 = 10%).",
    ("tiers", "buy_edge"): "Edge at or above this (and below Strong Buy) is Buy. Must not exceed the Strong Buy edge.",
    ("tiers", "preselect"): "Review rows ticked for the cart by default. Changes the review only, not the badges.",
    ("history", "min_obs"): "Prices needed (today's plus past ones in the window) before a historical tier shows.",
    ("history", "great_pct"): "Great price when today is in this cheapest share of past prices (0.20 = 20%).",
    ("history", "high_pct"): "High price when today is in this most expensive share. Great + High must not exceed 1.",
    ("history", "window_days"): "Only prices from this many days back count toward the historical tier.",
    ("filler", "tolerance"): "An edge at or below this counts as a near-tie the filler may move (0.01 = 1%).",
    ("filler", "max_moves"): "Most near-tie items the filler moves between stores to reach a minimum.",
    ("browser", "channel"): "Browser Playwright opens (msedge). Takes effect on the next run.",
    ("browser", "profile_dir"): "Signed-in browser profile folder. Takes effect on the next run.",
    ("browser", "headless"): "Experimental: run without a window. More likely to trigger bot checks.",
    ("browser", "page_delay_sec"): "Random pause between pages, in seconds (min, max).",
    ("browser", "burst_pause_sec"): "Longer pause after a burst of pages, in seconds (min, max).",
    ("browser", "burst_every_pages"): "Pages per burst (min, max).",
    ("browser", "max_pages_per_store"): "A run stops reading a store after this many pages.",
    ("schedule", "amazon_read"): "The daily automated Amazon read. Off: Amazon prices come from your Amazon List "
                                 "export. Takes effect after `arbiter schedule install` (or use `arbiter schedule "
                                 "pause` / `resume`).",
    ("schedule", "daily_at"): "Time of the daily Amazon price check (24-hour HH:MM). "
                              "Takes effect after running `arbiter schedule install` again.",
    ("schedule", "blocked_retry_min"): "Minutes before a scheduled run retries listings Amazon blocked.",
    ("web", "host"): "Address the web app listens on (127.0.0.1 or localhost). Restart arbiter serve after changing.",
    ("web", "port"): "Port of the web app. Restart arbiter serve (and run `arbiter schedule install` again) after changing.",
    ("sanity", "max_price_jump"): "Flag a price that changed more than this since the last run (0.50 = 50%).",
    ("sizes", "suggest_larger_threshold"): "Suggest a larger size when it is at least this much cheaper per unit "
                                           "(0.25 = 25%). Items can override it.",
    ("sizes", "suggest_smaller_threshold"): "Suggest a smaller size when it is at least this much cheaper per unit "
                                            "(0 = same or cheaper). Items can override it.",
    ("walmart", "list_url"): "Your Walmart List holding every tracked item (https://www.walmart.com/lists/...).",
    ("walmart", "export_dir"): "Folder the bookmarklets' exports (Walmart and Amazon) are saved to. "
                               "Empty = your Windows Downloads folder.",
    ("amazon", "list_url"): "Your Amazon List holding every tracked listing (https://www.amazon.com/hz/wishlist/ls/...).",
    ("slots", "enabled"): "Check Amazon same-day grocery delivery slots at the times below (one product page each).",
    ("slots", "notify"): "Show a Windows toast when the slots change: free, free next day, paid only, or none.",
    ("slots", "times"): "Times of the slot check (24-hour HH:MM). Takes effect after `arbiter schedule install`.",
    ("slots", "probe_asin"): "Pin the slot check to one Amazon ASIN. Empty = round-robin through grocery items (Produce, Dairy, Deli, Frozen).",
    ("amazon", "sns_carry_days"): "An Amazon list export has no Subscribe & Save price: use the S&S discount from a "
                                  "product-page read at most this many days old (0 = never).",
    ("amazon", "export_enabled"): "Automatically export your Amazon List to Downloads once each morning. "
                                  "Takes effect after `arbiter schedule install`.",
    ("amazon", "export_at"): "Time of the daily Amazon List export (24-hour HH:MM). "
                             "Takes effect after `arbiter schedule install`.",
}

PRESELECT_CHOICES = [("strong_buy", "Strong Buy"), ("buy", "Buy"), ("neutral", "Neutral")]


@dataclass(frozen=True)
class Field:
    section: str
    key: str
    kind: str  # text, bool, range, choices
    default: Any
    optional: bool = False

    @property
    def name(self) -> str:
        return f"{self.section}.{self.key}"

    @property
    def help(self) -> str:
        return HELP.get((self.section, self.key), "")

    @property
    def affects_evaluations(self) -> bool:
        return self.section in EVALUATION_SECTIONS and (self.section, self.key) not in EVALUATION_SKIP


def _kind(section: str, key: str, default: Any) -> str:
    if (section, key) == ("tiers", "preselect"):
        return "choices"
    if isinstance(default, bool):
        return "bool"
    if isinstance(default, list):
        return "range"
    return "text"


def fields() -> list[Field]:
    defaults = Settings()
    out = []
    for section, sec_info in Settings.model_fields.items():
        sec_default = getattr(defaults, section)
        for key, info in type(sec_default).model_fields.items():
            d = getattr(sec_default, key)
            out.append(Field(section, key, _kind(section, key, d), d, optional=not info.is_required() and d is None))
    return out


def sections() -> list[tuple[str, list[Field]]]:
    """Fields grouped by config section, in config.yaml's order."""
    out: dict[str, list[Field]] = {}
    for f in fields():
        out.setdefault(f.section, []).append(f)
    return list(out.items())


def show(v: Any) -> str:
    """A value as it appears in a form input."""
    if v is None:
        return ""
    if isinstance(v, float):
        return f"{v:g}"
    if isinstance(v, Decimal):
        return f"{v:f}"
    return str(v)


def form_values(settings: Settings) -> dict[str, Any]:
    """Current values keyed by field name, in the shape the template shows."""
    out = {}
    for f in fields():
        v = getattr(getattr(settings, f.section), f.key)
        if f.kind == "range":
            out[f.name] = [show(x) for x in v]
        elif f.kind in ("bool", "choices"):
            out[f.name] = v
        else:
            out[f.name] = show(v)
    return out


def defaults() -> dict[str, Any]:
    return form_values(Settings())


def parse_form(form) -> tuple[dict, dict[str, Any]]:
    """Form data -> (raw nested dict for Pydantic, values to show again if it does not validate)."""
    raw: dict[str, dict] = {}
    shown: dict[str, Any] = {}
    for f in fields():
        if f.kind == "bool":
            v: Any = form.get(f.name) == "1"
        elif f.kind == "choices":
            v = [c for c, _ in PRESELECT_CHOICES if c in form.getlist(f.name)]
        elif f.kind == "range":
            v = [str(x).strip() for x in form.getlist(f.name)]
        else:
            v = str(form.get(f.name, "")).strip()
            if v == "" and f.optional:
                v = None
        shown[f.name] = v if v is not None else ""
        raw.setdefault(f.section, {})[f.key] = v
    return raw, shown


def validation_errors(e: ValidationError) -> dict[str, str]:
    """Pydantic errors keyed by field name ("history.great_pct"), or by section for checks across fields."""
    out: dict[str, str] = {}
    for err in e.errors():
        loc = [str(x) for x in err["loc"] if not isinstance(x, int)]
        key = ".".join(loc[:2]) or "settings"
        msg = err["msg"].removeprefix("Value error, ")
        out.setdefault(key, msg)
    return out


def _yaml_value(v: Any):
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, list):
        seq = CommentedSeq([_yaml_value(x) for x in v])
        seq.fa.set_flow_style()
        return seq
    return v


def _yaml() -> YAML:
    y = YAML()  # round-trip: keeps comments, key order and quoting
    y.preserve_quotes = True
    y.width = 4096
    # Write None as `null` (ruamel's default leaves the value empty, which reads the same but
    # changes untouched lines such as `export_dir: null`).
    y.representer.add_representer(
        type(None), lambda r, _d: r.represent_scalar("tag:yaml.org,2002:null", "null"))
    return y


def changed_fields(old: Settings, new: Settings) -> list[Field]:
    return [f for f in fields()
            if getattr(getattr(old, f.section), f.key) != getattr(getattr(new, f.section), f.key)]


def write_settings(path: Path, new: Settings) -> list[Field]:
    """Write the values that differ from the file's current ones into config.yaml, keeping
    everything else (comments included) as it is. Returns the fields changed."""
    path = Path(path)
    old = load_settings(path)
    changed = changed_fields(old, new)
    if not changed:
        return []
    y = _yaml()
    text = path.read_bytes().decode("utf-8") if path.exists() else ""
    newline = "\r\n" if "\r\n" in text else "\n"  # keep the file's own line endings
    doc = y.load(text.replace("\r\n", "\n")) if text else None
    if not isinstance(doc, CommentedMap):
        doc = CommentedMap()
    for f in changed:
        section = doc.get(f.section)
        if not isinstance(section, CommentedMap):
            section = doc[f.section] = CommentedMap()
        section[f.key] = _yaml_value(getattr(getattr(new, f.section), f.key))
    # Write next to the file and swap it in, so a failure never leaves half a config.yaml.
    fd, tmp = tempfile.mkstemp(prefix=".config-", suffix=".yaml", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline=newline) as fh:
            y.dump(doc, fh)
        # Never write a file the app cannot load again.
        load_settings(tmp)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return changed
