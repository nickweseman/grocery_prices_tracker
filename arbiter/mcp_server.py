"""Streamable HTTP MCP server for Grocery Price Arbiter (`/mcp`).

Stateless JSON-RPC 2.0 over `POST /mcp` (plain JSON responses, matching the
Body Tracker MCP convention), gated by dual auth (static scrypt bearer token OR
OAuth 2.1 audience-bound JWT access token) with server-side scope enforcement
(`grocery:read`, `grocery:write`).
"""
from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, sessionmaker

from arbiter import carts as cartstep
from arbiter import items as catalog
from arbiter import settings_file as sf
from arbiter.attach import waiting_for
from arbiter.config import Settings, load_settings
from arbiter.db.models import Evaluation, IgnoredWarning, Observation, Option, Product, Run
from arbiter.evaluate import evaluate_run, evaluate_runs, thresholds, winner_unit_of
from arbiter.filler import apply_choices, plan_filler, subtotals
from arbiter.mcp_auth import (
    GROCERY_READ,
    GROCERY_WRITE,
    AuthPrincipal,
    ParsedScryptHash,
    resolve_auth_principal,
)
from arbiter.mcp_oauth import OAuthServer
from arbiter.pricing.history import is_all_time_low
from arbiter.review import (
    CROSS_LABEL,
    HIST_LABEL,
    UNIT_LABEL,
    all_past_units,
    build_review,
    current_run,
    fmt_duration,
    ignored_keys,
    latest_run,
    local,
    product_url,
    read_log,
    warnings_of,
)
from arbiter.runlog import RunLog
from arbiter.savings import run_savings, run_totals, savings_history
from arbiter.slots import by_day, by_hour, timeline

SERVER_NAME = "grocery-price-arbiter"
SERVER_VERSION = "1.0.0"
DEFAULT_PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = frozenset(
    {
        "2025-11-25",
        DEFAULT_PROTOCOL_VERSION,
        "2025-03-26",
        "2024-11-05",
    }
)

SERVER_INSTRUCTIONS = (
    "Grocery Price Arbiter tracks grocery items across Amazon grocery delivery and Walmart delivery, "
    "computes effective unit prices after coupons/S&S/Walmart Cash/card cashback, tracks Amazon same-day "
    "delivery slots, builds free-shipping cart plans, and estimates savings. "
    "Browser-launching actions (live price reads, login) are disabled over MCP."
)

READ_TOOLS: frozenset[str] = frozenset(
    {
        "get_review",
        "list_items",
        "get_item",
        "list_runs",
        "get_run",
        "get_cart_plan",
        "preview_cart_plan",
        "get_savings",
        "get_slots",
        "get_settings",
    }
)


def scope_for_tool(tool_name: str) -> str:
    """Fail-closed scope mapping: any tool not listed in READ_TOOLS requires grocery:write."""
    return GROCERY_READ if tool_name in READ_TOOLS else GROCERY_WRITE


class ToolExecutionError(Exception):
    """Raised by a tool handler to return an `isError: true` MCP tool result."""


def _json_default(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def _to_json_text(data: Any) -> str:
    return json.dumps(data, indent=2, default=_json_default)


def _dec_str(v: Decimal | None) -> str | None:
    if v is None:
        return None
    return f"{Decimal(v).normalize():f}"


def _money_float(v: Decimal | None) -> float | None:
    return None if v is None else float(Decimal(v))


def _iso_local(dt: datetime | None) -> str | None:
    lt = local(dt)
    return lt.isoformat(timespec="seconds") if lt is not None else None


def _fmt_validation(e: ValidationError) -> str:
    return "; ".join(f"{'.'.join(map(str, err['loc'])) or 'input'}: {err['msg']}" for err in e.errors())


def _serialize_option(opt: Option, sel: dict) -> dict[str, Any]:
    return {
        "id": opt.id,
        "product_id": opt.product_id,
        "store": opt.store,
        "listing_id": opt.listing_id,
        "size": _dec_str(opt.size),
        "qty": opt.qty,
        "role": opt.role,
        "active": opt.active,
        "url": product_url(sel, opt),
    }


def _serialize_product(prod: Product, sel: dict) -> dict[str, Any]:
    return {
        "id": prod.id,
        "name": prod.name,
        "category": prod.category,
        "active": prod.active,
        "size_unit": prod.size_unit,
        "size_unit_label": UNIT_LABEL.get(prod.size_unit, prod.size_unit),
        "suggest_larger_threshold": _dec_str(prod.suggest_larger_threshold),
        "suggest_smaller_threshold": _dec_str(prod.suggest_smaller_threshold),
        "notes": prod.notes,
        "options": [_serialize_option(o, sel) for o in prod.options],
    }


def _serialize_cell(cell) -> dict[str, Any]:
    return {
        "checked": cell.checked,
        "option_id": cell.option.id if cell.option else None,
        "listing_id": cell.option.listing_id if cell.option else None,
        "available": cell.available,
        "net_price": _money_float(cell.net),
        "cart_price": _money_float(cell.cart_price),
        "size": _dec_str(cell.size),
        "unit": cell.unit,
        "unit_cents": _money_float(cell.unit_cents),
        "url": cell.url,
        "notes": list(cell.notes),
        "status": cell.status,
    }


def _serialize_review_row(row, min_obs: int) -> dict[str, Any]:
    return {
        "item_id": row.item.id,
        "name": row.item.name,
        "category": row.item.category,
        "size_unit": row.item.size_unit,
        "winner": row.winner,
        "channel": row.channel,
        "sns": row.sns,
        "edge_pct": _money_float(row.edge),
        "cross_tier": row.cross_tier,
        "cross_label": row.cross_label,
        "hist_tier": row.hist_tier,
        "hist_label": row.hist_label(min_obs),
        "hist_n": row.hist_n,
        "all_time_low": row.all_time_low,
        "preselected_approve": row.approve,
        "qty": row.qty,
        "chosen_option_id": row.chosen,
        "planned": row.planned,
        "added_qty": row.added_qty,
        "amazon": _serialize_cell(row.amazon),
        "walmart": _serialize_cell(row.walmart),
        "size_tips": [
            {
                "larger": t.larger,
                "option_id": t.choice.option.id,
                "store": t.choice.option.store,
                "label": t.choice.label,
                "cart_price": _money_float(t.choice.cart_price),
                "unit_cents": _money_float(t.choice.unit_cents),
                "discount_pct": _money_float(t.discount),
                "extra_cost": _money_float(t.extra_cost),
            }
            for t in row.tips
        ],
        "choices": [
            {
                "option_id": c.option.id,
                "store": c.option.store,
                "role": c.option.role,
                "label": c.label,
                "cart_price": _money_float(c.cart_price),
                "unit_cents": _money_float(c.unit_cents),
                "default_qty": c.option.qty,
            }
            for c in row.choices
        ],
    }


# ---- tool definitions --------------------------------------------------------------

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "get_review",
        "description": "Get the price-comparison review for the latest completed run (or a specific run_id): winners, edges, cross-store & historical tiers, S&S picks, unavailable items, size suggestions, and needs-attention warnings.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "integer", "description": "Optional run ID (defaults to latest completed run)."},
                "category": {"type": "string", "description": "Optional category filter (e.g. Produce, Dairy, Frozen)."},
                "winner": {"type": "string", "enum": ["amazon", "walmart"], "description": "Optional winner filter."},
                "cross_tier": {"type": "string", "enum": ["strong_buy", "buy", "neutral"], "description": "Optional cross-store tier filter."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "list_items",
        "description": "List tracked grocery items (products) and their Amazon/Walmart store listings.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "search": {"type": "string", "description": "Optional substring filter on item name or notes."},
                "category": {"type": "string", "description": "Optional exact category filter (case-insensitive)."},
                "include_inactive": {"type": "boolean", "default": False, "description": "Include deactivated items."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_item",
        "description": "Get full details for one item: store options, latest evaluation, recent price observations, and ignored warnings.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "item_id": {"type": "integer", "description": "Product ID."},
                "history_limit": {"type": "integer", "default": 30, "minimum": 1, "maximum": 200, "description": "Max recent observations to return."},
            },
            "required": ["item_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_runs",
        "description": "List recent price-check and export runs with timestamps, triggers, status, tier counts, and estimated savings.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 100},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_run",
        "description": "Get details for a specific run: metadata, waiting-for-store state, savings breakdown, and recent run-log events.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "integer", "description": "Run ID."},
            },
            "required": ["run_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_cart_plan",
        "description": "Get the saved cart plan for a run (default: latest completed run), including per-store lines, subtotals, shortfalls, added quantities, and cart-add URLs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "integer", "description": "Optional run ID (defaults to latest completed run)."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "preview_cart_plan",
        "description": "Dry-run the free-shipping filler pass for a set of approved items on a run without saving. Returns proposed moves, suggested extras, subtotals, shortfalls, and cart-add URLs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "integer", "description": "Optional run ID (defaults to latest completed run)."},
                "items": {
                    "type": "array",
                    "description": "Items to approve. Each object has item_id and optional option_id and qty.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "item_id": {"type": "integer"},
                            "option_id": {"type": "integer"},
                            "qty": {"type": "integer", "minimum": 1, "maximum": 99},
                        },
                        "required": ["item_id"],
                        "additionalProperties": False,
                    },
                },
                "apply_moves": {"type": "array", "items": {"type": "string"}, "description": "Optional move keys to apply (defaults to all proposed filler moves)."},
                "apply_extras": {"type": "array", "items": {"type": "string"}, "description": "Optional extra keys to apply."},
            },
            "required": ["items"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_savings",
        "description": "Get estimated savings against buying everything at Walmart: total to date, by month, and per run.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "get_slots",
        "description": "Get Amazon same-day grocery delivery slot history: latest check, by-day timeline, and by-hour availability counts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "days": {"type": "integer", "default": 14, "minimum": 1, "maximum": 90},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_settings",
        "description": "Get current config.yaml settings (cashback, minimums, tiers, history, filler, sizes, schedule, slots, walmart, amazon).",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    # ---- Write tools ----
    {
        "name": "add_item",
        "description": "Add a new grocery item to the catalog with its preferred Amazon and/or Walmart listing(s).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "size_unit": {"type": "string", "enum": ["oz", "fl_oz", "count"]},
                "category": {"type": "string"},
                "notes": {"type": "string"},
                "amazon_listing": {"type": "string", "description": "Amazon ASIN or product URL."},
                "amazon_size": {"type": "number", "description": "Size in size_unit (required if amazon_listing is given)."},
                "amazon_qty": {"type": "integer", "default": 1, "minimum": 1},
                "walmart_listing": {"type": "string", "description": "Walmart item ID or product URL."},
                "walmart_size": {"type": "number", "description": "Size in size_unit (required if walmart_listing is given)."},
                "walmart_qty": {"type": "integer", "default": 1, "minimum": 1},
            },
            "required": ["name", "size_unit"],
            "additionalProperties": False,
        },
    },
    {
        "name": "update_item",
        "description": "Update an existing item's name, category, size_unit, notes, size-suggestion thresholds, or active flag.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "item_id": {"type": "integer"},
                "name": {"type": "string"},
                "category": {"type": ["string", "null"]},
                "size_unit": {"type": "string", "enum": ["oz", "fl_oz", "count"]},
                "notes": {"type": ["string", "null"]},
                "suggest_larger_threshold": {"type": ["number", "string", "null"], "description": "Fraction (0.25) or percent ('25%'), or null to use default."},
                "suggest_smaller_threshold": {"type": ["number", "string", "null"], "description": "Fraction (0) or percent ('0%'), or null to use default."},
                "active": {"type": "boolean"},
            },
            "required": ["item_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "delete_item",
        "description": "Permanently delete a catalog item, its store options, and all of its price history. Requires confirm=true.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "item_id": {"type": "integer"},
                "confirm": {"type": "boolean", "description": "Must be true to confirm permanent deletion."},
            },
            "required": ["item_id", "confirm"],
            "additionalProperties": False,
        },
    },
    {
        "name": "add_option",
        "description": "Add a store listing (size option) to an existing item.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "item_id": {"type": "integer"},
                "store": {"type": "string", "enum": ["amazon", "walmart"]},
                "listing_id": {"type": "string", "description": "ASIN, Walmart item ID, or product URL."},
                "size": {"type": "number"},
                "qty": {"type": "integer", "default": 1, "minimum": 1},
                "role": {"type": "string", "enum": ["preferred", "other"], "default": "other"},
            },
            "required": ["item_id", "store", "listing_id", "size"],
            "additionalProperties": False,
        },
    },
    {
        "name": "update_option",
        "description": "Update an existing store listing's size, qty, role (preferred/other), or active flag.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "option_id": {"type": "integer"},
                "size": {"type": "number"},
                "qty": {"type": "integer", "minimum": 1},
                "role": {"type": "string", "enum": ["preferred", "other"]},
                "active": {"type": "boolean"},
            },
            "required": ["option_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "delete_option",
        "description": "Permanently remove a store listing and its price observations from an item. Requires confirm=true.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "option_id": {"type": "integer"},
                "confirm": {"type": "boolean", "description": "Must be true to confirm deletion."},
            },
            "required": ["option_id", "confirm"],
            "additionalProperties": False,
        },
    },
    {
        "name": "save_cart_plan",
        "description": "Save an approved cart plan (with optional filler moves/extras) for a run and return the Amazon/Walmart cart-add URLs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "integer", "description": "Optional run ID (defaults to latest completed run)."},
                "items": {
                    "type": "array",
                    "description": "Approved items. Each object has item_id and optional option_id and qty.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "item_id": {"type": "integer"},
                            "option_id": {"type": "integer"},
                            "qty": {"type": "integer", "minimum": 1, "maximum": 99},
                        },
                        "required": ["item_id"],
                        "additionalProperties": False,
                    },
                },
                "apply_moves": {"type": "array", "items": {"type": "string"}, "description": "Optional move keys to apply (defaults to all proposed filler moves)."},
                "apply_extras": {"type": "array", "items": {"type": "string"}, "description": "Optional extra keys to apply."},
            },
            "required": ["items"],
            "additionalProperties": False,
        },
    },
    {
        "name": "mark_cart_added",
        "description": "Mark all currently pending cart-plan lines for a store (amazon or walmart) as added on a run.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "store": {"type": "string", "enum": ["amazon", "walmart"]},
                "run_id": {"type": "integer", "description": "Optional run ID (defaults to latest completed run)."},
            },
            "required": ["store"],
            "additionalProperties": False,
        },
    },
    {
        "name": "ignore_warning",
        "description": "Ignore a specific Needs-attention warning message for an option so it stops showing on review.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "option_id": {"type": "integer"},
                "message": {"type": "string", "minLength": 1, "maxLength": 2000},
            },
            "required": ["option_id", "message"],
            "additionalProperties": False,
        },
    },
    {
        "name": "unignore_warning",
        "description": "Restore a previously ignored Needs-attention warning for an option.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "option_id": {"type": "integer"},
                "message": {"type": "string", "minLength": 1, "maxLength": 2000},
            },
            "required": ["option_id", "message"],
            "additionalProperties": False,
        },
    },
    {
        "name": "update_settings",
        "description": "Update validated config.yaml settings by passing a partial nested dict (e.g. {\"minimums\": {\"amazon\": 25}, \"tiers\": {\"buy_edge\": 0.04}}). Optionally re-evaluates runs if evaluation-affecting settings changed.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "changes": {"type": "object", "description": "Nested dict of config.yaml sections and keys to update."},
                "reevaluate": {"type": "boolean", "default": False, "description": "Re-evaluate all runs after saving if evaluation-affecting settings changed."},
            },
            "required": ["changes"],
            "additionalProperties": False,
        },
    },
    {
        "name": "reevaluate_runs",
        "description": "Recompute winners, edges, and historical tiers for one run (run_id) or all finished runs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "integer", "description": "Optional run ID; omit to re-evaluate all finished runs."},
            },
            "additionalProperties": False,
        },
    },
]


def _deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _resolve_run(s: Session, run_id: int | None) -> Run:
    run = s.get(Run, run_id) if run_id is not None else latest_run(s)
    if run is None:
        raise ToolExecutionError(f"No run {run_id}." if run_id is not None else "No completed runs exist yet.")
    return run


def _build_plan_from_args(
    s: Session,
    run: Run,
    settings: Settings,
    args: dict[str, Any],
) -> tuple[list, list, list[str], Any]:
    raw_items = args.get("items")
    if not isinstance(raw_items, list):
        raise ToolExecutionError("'items' must be a list of item selections.")
    approve: set[int] = set()
    options_map: dict[int, str] = {}
    qtys_map: dict[int, str] = {}
    for entry in raw_items:
        if not isinstance(entry, dict) or "item_id" not in entry:
            raise ToolExecutionError("Each item entry must be an object with 'item_id'.")
        pid = int(entry["item_id"])
        approve.add(pid)
        if entry.get("option_id") is not None:
            options_map[pid] = str(int(entry["option_id"]))
        if entry.get("qty") is not None:
            qtys_map[pid] = str(int(entry["qty"]))

    items = cartstep.run_items(s, run, settings)
    items_by_id = {it.product_id: it for it in items}
    for pid in approve:
        if pid not in options_map:
            it = items_by_id.get(pid)
            if it is not None:
                pick = it.preferred_at(it.winner) if it.winner else None
                if pick is None and it.picks:
                    pick = it.picks[0]
                if pick is not None:
                    options_map[pid] = str(pick.option_id)
    base, notes = cartstep.plan_from_form(items, approve, options_map, qtys_map, cartstep.added_rows(s, run.id))
    filler_res = plan_filler(items, base, settings.minimums, settings.filler, settings.cashback)
    if "apply_moves" in args and args["apply_moves"] is not None:
        move_keys = {str(k) for k in args["apply_moves"]}
    else:
        move_keys = {m.key for m in filler_res.moves}
    extra_keys = {str(k) for k in (args.get("apply_extras") or [])}
    final, more_notes = apply_choices(
        items, base, move_keys, extra_keys, settings.cashback, settings.filler.tolerance
    )
    return base, final, notes + more_notes, filler_res


def _serialize_plan_lines(lines, settings: Settings, sel: dict) -> dict[str, Any]:
    pend = cartstep.pending_from_lines(lines)
    sub = subtotals(lines)
    return {
        "lines": [
            {
                "item_id": l.item.product_id,
                "name": l.item.name,
                "option_id": l.pick.option_id,
                "store": l.store,
                "listing_id": l.pick.listing_id,
                "label": l.pick.label,
                "qty": l.qty,
                "unit_price": _money_float(l.pick.price),
                "line_subtotal": _money_float(l.cost),
                "source": l.source,
                "added_qty": l.added_qty,
            }
            for l in sorted(lines, key=lambda x: (x.store, x.item.name.lower()))
        ],
        "subtotals": {k: _money_float(v) for k, v in sub.items()},
        "shortfalls": cartstep.shortfall_messages(lines, settings),
        "cart_urls": cartstep.cart_urls(pend, sel),
    }


def register_mcp_routes(
    app: FastAPI,
    *,
    session_factory: sessionmaker[Session],
    config_path: Path,
    data_dir: Path,
    selectors: dict,
    static_token_hash: ParsedScryptHash | None,
    oauth_server: OAuthServer | None,
) -> None:
    """Mount OAuth 2.1 metadata/auth endpoints (when configured) and dual-auth `/mcp` on `app`."""

    if oauth_server is not None:
        app.add_api_route(
            "/.well-known/oauth-protected-resource",
            oauth_server.protected_resource_metadata,
            methods=["GET"],
            include_in_schema=False,
        )
        app.add_api_route(
            "/.well-known/oauth-protected-resource/mcp",
            oauth_server.protected_resource_metadata,
            methods=["GET"],
            include_in_schema=False,
        )
        app.add_api_route(
            "/.well-known/oauth-authorization-server",
            oauth_server.authorization_server_metadata,
            methods=["GET"],
            include_in_schema=False,
        )
        app.add_api_route(
            "/oauth/register",
            oauth_server.register_client,
            methods=["POST"],
            include_in_schema=False,
        )
        app.add_api_route(
            "/oauth/authorize",
            oauth_server.authorize_get,
            methods=["GET"],
            include_in_schema=False,
        )
        app.add_api_route(
            "/oauth/authorize",
            oauth_server.authorize_post,
            methods=["POST"],
            include_in_schema=False,
        )
        app.add_api_route(
            "/oauth/token",
            oauth_server.token_endpoint,
            methods=["POST"],
            include_in_schema=False,
        )

    def _www_auth_401() -> str:
        if oauth_server is not None:
            return (
                f'Bearer resource_metadata="{oauth_server.resource_metadata_url}", '
                f'scope="{GROCERY_READ} {GROCERY_WRITE}"'
            )
        return "Bearer"

    def _www_auth_403(needed_scope: str) -> str:
        parts = ['Bearer error="insufficient_scope"', f'scope="{needed_scope}"']
        if oauth_server is not None:
            parts.append(f'resource_metadata="{oauth_server.resource_metadata_url}"')
        return ", ".join(parts)

    def _dispatch_tool(name: str, args: dict[str, Any]) -> Any:
        settings = load_settings(config_path)
        with session_factory() as s:
            if name == "get_review":
                run = _resolve_run(s, args.get("run_id"))
                rv = build_review(s, run, settings, selectors)
                rows = rv.rows
                cat = args.get("category")
                if cat:
                    rows = [r for r in rows if (r.item.category or "").lower() == str(cat).strip().lower()]
                win = args.get("winner")
                if win:
                    rows = [r for r in rows if r.winner == win]
                tier = args.get("cross_tier")
                if tier:
                    rows = [r for r in rows if r.cross_tier == tier]
                return {
                    "run": {
                        "id": run.id,
                        "started_at": _iso_local(run.started_at),
                        "finished_at": _iso_local(run.finished_at),
                        "duration": rv.duration,
                        "trigger": run.trigger,
                        "status": run.status,
                        "waiting_for": waiting_for(s, run),
                        "has_plan": rv.has_plan,
                        "warnings": rv.warnings,
                        "blocked": rv.blocked,
                        "signed_out": rv.signed_out,
                    },
                    "saved_to_date": _money_float(savings_history(s, settings).total),
                    "rows": [_serialize_review_row(r, settings.history.min_obs) for r in rows],
                    "sns_picks": [_serialize_review_row(r, settings.history.min_obs) for r in rv.sns_picks],
                    "unavailable": [
                        {
                            "item_id": r.item.id,
                            "name": r.item.name,
                            "category": r.item.category,
                            "other_sizes": [
                                {
                                    "option_id": c.option.id,
                                    "store": c.option.store,
                                    "label": c.label,
                                    "cart_price": _money_float(c.cart_price),
                                    "unit_cents": _money_float(c.unit_cents),
                                }
                                for c in r.other_sizes
                            ],
                        }
                        for r in rv.unavailable
                    ],
                    "attention": [
                        {
                            "item_id": a.item.id,
                            "item_name": a.item.name,
                            "option_id": a.option.id,
                            "store": a.store,
                            "message": a.message,
                        }
                        for a in rv.attention
                    ],
                    "ignored_warnings_count": rv.ignored,
                }

            if name == "list_items":
                rows = catalog.list_products(
                    s,
                    include_inactive=bool(args.get("include_inactive", False)),
                    search=args.get("search") or None,
                )
                cat = args.get("category")
                if cat:
                    rows = [p for p in rows if (p.category or "").lower() == str(cat).strip().lower()]
                return {
                    "count": len(rows),
                    "items": [_serialize_product(p, selectors) for p in rows],
                }

            if name == "get_item":
                item_id = int(args["item_id"])
                item = s.get(Product, item_id)
                if item is None:
                    raise ToolExecutionError(f"No item with id {item_id}.")
                limit = int(args.get("history_limit", 30))
                option_ids = [o.id for o in item.options]
                obs_rows = (
                    s.execute(
                        select(Observation, Run, Option)
                        .join(Run, Run.id == Observation.run_id)
                        .join(Option, Option.id == Observation.option_id)
                        .where(Observation.option_id.in_(option_ids))
                        .order_by(Run.started_at.desc(), Option.store, Option.id)
                        .limit(limit)
                    ).all()
                    if option_ids
                    else []
                )
                latest_ev = s.execute(
                    select(Evaluation, Run)
                    .join(Run, Run.id == Evaluation.run_id)
                    .where(Evaluation.product_id == item_id)
                    .order_by(Run.started_at.desc())
                    .limit(1)
                ).first()
                ignored = s.execute(
                    select(IgnoredWarning, Option)
                    .join(Option, Option.id == IgnoredWarning.option_id)
                    .where(Option.product_id == item_id)
                    .order_by(IgnoredWarning.created_at)
                ).all()
                atl = False
                latest_eval_dict = None
                if latest_ev is not None:
                    ev, ev_run = latest_ev
                    u = winner_unit_of(ev)
                    if u is not None:
                        atl = is_all_time_low(u, all_past_units(s, ev_run, item_id))
                    latest_eval_dict = {
                        "run_id": ev.run_id,
                        "run_started_at": _iso_local(ev_run.started_at),
                        "winner": ev.winner,
                        "winner_channel": ev.winner_channel,
                        "amazon_effective_unit": _money_float(ev.amazon_effective_unit),
                        "walmart_effective_unit": _money_float(ev.walmart_effective_unit),
                        "edge_pct": _money_float(ev.edge_pct),
                        "cross_tier": ev.cross_tier,
                        "cross_label": CROSS_LABEL.get(ev.cross_tier or "", ""),
                        "hist_tier": ev.hist_tier,
                        "hist_label": HIST_LABEL.get(ev.hist_tier or "", ""),
                        "hist_n": ev.hist_n,
                        "all_time_low": atl,
                    }
                larger_t, smaller_t = thresholds(item, settings)
                return {
                    "item": _serialize_product(item, selectors),
                    "effective_thresholds": {
                        "suggest_larger": _dec_str(larger_t),
                        "suggest_smaller": _dec_str(smaller_t),
                    },
                    "latest_evaluation": latest_eval_dict,
                    "recent_observations": [
                        {
                            "run_id": r.id,
                            "run_started_at": _iso_local(r.started_at),
                            "option_id": opt.id,
                            "store": obs.store,
                            "listing_id": opt.listing_id,
                            "size": _dec_str(opt.size),
                            "available": obs.available,
                            "list_price": _money_float(obs.list_price),
                            "sns_price": _money_float(obs.sns_price),
                            "coupon_type": obs.coupon_type,
                            "coupon_value": _money_float(obs.coupon_value),
                            "walmart_cash": _money_float(obs.walmart_cash),
                            "warnings": warnings_of(obs),
                        }
                        for obs, r, opt in obs_rows
                    ],
                    "ignored_warnings": [
                        {
                            "option_id": iw.option_id,
                            "store": opt.store,
                            "message": iw.message,
                            "created_at": _iso_local(iw.created_at),
                        }
                        for iw, opt in ignored
                    ],
                }

            if name == "list_runs":
                limit = int(args.get("limit", 20))
                runs = s.scalars(select(Run).order_by(Run.started_at.desc(), Run.id.desc()).limit(limit)).all()
                run_ids = [r.id for r in runs]
                counts: dict[int, dict[str, int]] = {}
                stores_map: dict[int, list[str]] = {}
                if run_ids:
                    for rid, tier, n in s.execute(
                        select(Evaluation.run_id, Evaluation.cross_tier, func.count())
                        .where(Evaluation.run_id.in_(run_ids))
                        .group_by(Evaluation.run_id, Evaluation.cross_tier)
                    ):
                        counts.setdefault(rid, {})[tier or "none"] = n
                    for rid, st in s.execute(
                        select(Observation.run_id, Observation.store)
                        .where(Observation.run_id.in_(run_ids))
                        .distinct()
                    ):
                        stores_map.setdefault(rid, []).append(st)
                saved = run_totals(s, settings)
                return {
                    "runs": [
                        {
                            "id": r.id,
                            "started_at": _iso_local(r.started_at),
                            "finished_at": _iso_local(r.finished_at),
                            "duration": fmt_duration(r.started_at, r.finished_at),
                            "trigger": r.trigger,
                            "status": r.status,
                            "error_summary": r.error_summary,
                            "stores": sorted(stores_map.get(r.id, [])),
                            "tier_counts": counts.get(r.id, {}),
                            "saved": _money_float(saved.get(r.id)),
                        }
                        for r in runs
                    ]
                }

            if name == "get_run":
                run = _resolve_run(s, int(args["run_id"]))
                events = read_log(data_dir / "logs" / f"run-{run.id}.jsonl")
                rs = run_savings(s, run, settings)
                return {
                    "run": {
                        "id": run.id,
                        "started_at": _iso_local(run.started_at),
                        "finished_at": _iso_local(run.finished_at),
                        "duration": fmt_duration(run.started_at, run.finished_at),
                        "trigger": run.trigger,
                        "status": run.status,
                        "error_summary": run.error_summary,
                        "waiting_for": waiting_for(s, run),
                    },
                    "savings": {
                        "total": _money_float(rs.total),
                        "items": [
                            {
                                "item_id": i.item_id,
                                "name": i.name,
                                "qty": i.qty,
                                "amazon_unit": _money_float(i.amazon_unit),
                                "walmart_unit": _money_float(i.walmart_unit),
                                "saved": _money_float(i.saved),
                                "note": i.note,
                            }
                            for i in rs.items
                        ],
                    },
                    "events": events[-100:],
                }

            if name == "get_cart_plan":
                run = _resolve_run(s, args.get("run_id"))
                lines = cartstep.plan_lines(s, run, settings)
                pend = cartstep.pending(s, run.id)
                return {
                    "run_id": run.id,
                    "has_plan": bool(cartstep.plan_rows(s, run.id)),
                    **_serialize_plan_lines(lines, settings, selectors),
                    "pending_counts": {st: len(pend[st]) for st in ("amazon", "walmart")},
                    "pending_cart_urls": cartstep.cart_urls(pend, selectors),
                }

            if name == "preview_cart_plan":
                run = _resolve_run(s, args.get("run_id"))
                _base, final, notes, filler_res = _build_plan_from_args(s, run, settings, args)
                return {
                    "run_id": run.id,
                    "notes": notes,
                    "proposed_moves": [
                        {
                            "key": m.key,
                            "item_id": m.product_id,
                            "name": m.name,
                            "from_store": m.from_pick.store,
                            "to_store": m.to_pick.store,
                            "extra_cost": _money_float(m.extra_cost),
                        }
                        for m in filler_res.moves
                    ],
                    "suggested_extras": [
                        {
                            "key": e.key,
                            "kind": e.kind,
                            "store": e.store,
                            "item_id": e.product_id,
                            "name": e.name,
                            "added_subtotal": _money_float(e.add),
                            "text": e.text,
                            "detail": e.detail,
                        }
                        for e in filler_res.extras
                    ],
                    **_serialize_plan_lines(final, settings, selectors),
                }

            if name == "get_savings":
                hist = savings_history(s, settings)
                return {
                    "total_saved": _money_float(hist.total),
                    "months": [
                        {
                            "label": m.label,
                            "runs": m.runs,
                            "items": m.items,
                            "saved": _money_float(m.saved),
                        }
                        for m in hist.months
                    ],
                    "runs": [
                        {
                            "run_id": rs.run.id,
                            "started_at": _iso_local(rs.run.started_at),
                            "items_count": len(rs.items),
                            "saved": _money_float(rs.total),
                        }
                        for rs in hist.runs
                    ],
                }

            if name == "get_slots":
                days = int(args.get("days", 14))
                checks = timeline(s, days=days)
                names = dict(
                    s.execute(
                        select(Option.listing_id, Product.name)
                        .join(Product, Product.id == Option.product_id)
                        .where(Option.store == "amazon")
                    ).all()
                )
                latest_check = checks[-1] if checks else None
                return {
                    "window_days": days,
                    "latest": (
                        {
                            "checked_at": _iso_local(latest_check.checked_at),
                            "state": latest_check.state,
                            "source": latest_check.source,
                            "asin": latest_check.asin,
                            "item_name": names.get(latest_check.asin) if latest_check.asin else None,
                            "detail": latest_check.detail,
                        }
                        if latest_check
                        else None
                    ),
                    "by_hour": [
                        {"hour": h, "counts": counts}
                        for h, counts in by_hour(checks)
                    ],
                    "by_day": [
                        {
                            "date": d.isoformat(),
                            "checks": [
                                {
                                    "time": m.at.strftime("%H:%M"),
                                    "state": m.state,
                                    "label": m.label,
                                    "source": m.source,
                                    "asin": m.asin,
                                    "item_name": m.item_name,
                                    "detail": m.detail,
                                }
                                for m in marks
                            ],
                        }
                        for d, marks in by_day(checks, names)
                    ],
                }

            if name == "get_settings":
                return settings.model_dump(mode="json")

            # ---- Write tools ----
            if name == "add_item":
                try:
                    pdata = catalog.ProductIn.model_validate(
                        {
                            "name": args["name"],
                            "size_unit": args["size_unit"],
                            "category": args.get("category"),
                            "notes": args.get("notes"),
                        }
                    )
                    options: list[catalog.OptionIn] = []
                    for store in ("amazon", "walmart"):
                        listing = args.get(f"{store}_listing")
                        if listing:
                            size = args.get(f"{store}_size")
                            if size is None:
                                raise ToolExecutionError(f"{store}_size is required when {store}_listing is provided.")
                            options.append(
                                catalog.OptionIn.model_validate(
                                    {
                                        "store": store,
                                        "listing_id": listing,
                                        "size": size,
                                        "qty": args.get(f"{store}_qty", 1),
                                    }
                                )
                            )
                    item = catalog.add_product(s, pdata, options)
                except ValidationError as e:
                    s.rollback()
                    raise ToolExecutionError(_fmt_validation(e))
                except ValueError as e:
                    s.rollback()
                    raise ToolExecutionError(str(e))
                return {"created": True, "item": _serialize_product(item, selectors)}

            if name == "update_item":
                item_id = int(args["item_id"])
                item = s.get(Product, item_id)
                if item is None:
                    raise ToolExecutionError(f"No item with id {item_id}.")
                try:
                    if "suggest_larger_threshold" in args and args["suggest_larger_threshold"] is None:
                        item.suggest_larger_threshold = None
                    if "suggest_smaller_threshold" in args and args["suggest_smaller_threshold"] is None:
                        item.suggest_smaller_threshold = None
                    changes = {
                        k: v
                        for k, v in args.items()
                        if k
                        in (
                            "name",
                            "category",
                            "size_unit",
                            "notes",
                            "suggest_larger_threshold",
                            "suggest_smaller_threshold",
                            "active",
                        )
                        and not (k in ("suggest_larger_threshold", "suggest_smaller_threshold") and v is None)
                    }
                    updated = catalog.update_product(s, item_id, **changes)
                except ValidationError as e:
                    s.rollback()
                    raise ToolExecutionError(_fmt_validation(e))
                except (LookupError, ValueError) as e:
                    s.rollback()
                    raise ToolExecutionError(str(e))
                return {"updated": True, "item": _serialize_product(updated, selectors)}

            if name == "delete_item":
                if args.get("confirm") is not True:
                    raise ToolExecutionError("delete_item requires confirm=true.")
                item_id = int(args["item_id"])
                try:
                    item = catalog.get_product(s, item_id)
                    item_name = item.name
                    catalog.delete_product(s, item_id)
                except LookupError as e:
                    raise ToolExecutionError(str(e))
                return {"deleted": True, "item_id": item_id, "name": item_name}

            if name == "add_option":
                item_id = int(args["item_id"])
                try:
                    opt = catalog.add_option(
                        s,
                        item_id,
                        catalog.OptionIn.model_validate(
                            {
                                "store": args["store"],
                                "listing_id": args["listing_id"],
                                "size": args["size"],
                                "qty": args.get("qty", 1),
                                "role": args.get("role", "other"),
                            }
                        ),
                    )
                except ValidationError as e:
                    s.rollback()
                    raise ToolExecutionError(_fmt_validation(e))
                except (LookupError, ValueError) as e:
                    s.rollback()
                    raise ToolExecutionError(str(e))
                return {"created": True, "option": _serialize_option(opt, selectors)}

            if name == "update_option":
                option_id = int(args["option_id"])
                changes = {k: v for k, v in args.items() if k in ("size", "qty", "role", "active")}
                try:
                    opt = catalog.update_option(s, option_id, **changes)
                except ValidationError as e:
                    s.rollback()
                    raise ToolExecutionError(_fmt_validation(e))
                except (LookupError, ValueError) as e:
                    s.rollback()
                    raise ToolExecutionError(str(e))
                return {"updated": True, "option": _serialize_option(opt, selectors)}

            if name == "delete_option":
                if args.get("confirm") is not True:
                    raise ToolExecutionError("delete_option requires confirm=true.")
                option_id = int(args["option_id"])
                try:
                    catalog.delete_option(s, option_id)
                except (LookupError, ValueError) as e:
                    s.rollback()
                    raise ToolExecutionError(str(e))
                return {"deleted": True, "option_id": option_id}

            if name == "save_cart_plan":
                run = _resolve_run(s, args.get("run_id"))
                _base, final, notes, _filler_res = _build_plan_from_args(s, run, settings, args)
                if not final:
                    raise ToolExecutionError("Nothing to save: select at least one available item.")
                notes = notes + cartstep.save_plan(s, run.id, final)
                pend = cartstep.pending(s, run.id)
                return {
                    "saved": True,
                    "run_id": run.id,
                    "notes": notes,
                    **_serialize_plan_lines(final, settings, selectors),
                    "pending_cart_urls": cartstep.cart_urls(pend, selectors),
                }

            if name == "mark_cart_added":
                store = str(args["store"])
                if store not in ("amazon", "walmart"):
                    raise ToolExecutionError("store must be 'amazon' or 'walmart'.")
                run = _resolve_run(s, args.get("run_id"))
                pend = cartstep.pending(s, run.id)
                if not pend[store]:
                    return {"run_id": run.id, "store": store, "marked": 0, "note": "No pending lines for this store."}
                url = cartstep.cart_urls(pend, selectors)[store]
                n = cartstep.mark_added(s, run.id, [(p.option_id, p.qty) for p in pend[store]])
                RunLog(data_dir / "logs" / f"run-{run.id}.jsonl").event(
                    "cart_marked_added",
                    store=store,
                    url=url,
                    lines=[[p.option_id, p.qty] for p in pend[store]],
                )
                return {"run_id": run.id, "store": store, "marked": n}

            if name == "ignore_warning":
                option_id = int(args["option_id"])
                message = str(args["message"])
                if s.get(Option, option_id) is None:
                    raise ToolExecutionError(f"No option with id {option_id}.")
                known = ignored_keys(s)
                added = False
                if (option_id, message) not in known:
                    s.add(IgnoredWarning(option_id=option_id, message=message))
                    s.commit()
                    added = True
                return {"ignored": True, "added": added, "option_id": option_id, "message": message}

            if name == "unignore_warning":
                option_id = int(args["option_id"])
                message = str(args["message"])
                res = s.execute(
                    delete(IgnoredWarning).where(
                        IgnoredWarning.option_id == option_id,
                        IgnoredWarning.message == message,
                    )
                )
                s.commit()
                return {"unignored": True, "removed": res.rowcount or 0, "option_id": option_id, "message": message}

            if name == "update_settings":
                changes = args.get("changes")
                if not isinstance(changes, dict) or not changes:
                    raise ToolExecutionError("'changes' must be a non-empty object.")
                merged = _deep_merge(settings.model_dump(mode="python"), changes)
                try:
                    new_settings = Settings.model_validate(merged)
                except ValidationError as e:
                    raise ToolExecutionError(_fmt_validation(e))
                changed_fields = sf.write_settings(config_path, new_settings)
                affects_eval = any(f.affects_evaluations for f in changed_fields)
                reevaluated: list[int] = []
                if args.get("reevaluate") and affects_eval:
                    if current_run(s) is not None:
                        raise ToolExecutionError("Settings saved, but a run is in progress so re-evaluation was skipped.")
                    reevaluated = evaluate_runs(s, new_settings, only_missing=False)
                return {
                    "saved": True,
                    "changed": [f"{f.section}.{f.key}" for f in changed_fields],
                    "affects_evaluations": affects_eval,
                    "reevaluated_runs": reevaluated,
                }

            if name == "reevaluate_runs":
                if current_run(s) is not None:
                    raise ToolExecutionError("A run is currently in progress; try again after it finishes.")
                if args.get("run_id") is not None:
                    rid = int(args["run_id"])
                    try:
                        rows = evaluate_run(s, rid, settings)
                    except LookupError as e:
                        raise ToolExecutionError(str(e))
                    return {"reevaluated_runs": [rid], "items_evaluated": len(rows)}
                done = evaluate_runs(s, settings, only_missing=False)
                return {"reevaluated_runs": done}

            raise ToolExecutionError(f"Unknown tool: {name}")

    def _authenticate(request: Request) -> tuple[AuthPrincipal | None, Response | None]:
        auth_headers = request.headers.getlist("authorization")
        principal, err = resolve_auth_principal(auth_headers, static_token_hash, oauth_server)
        if principal is None:
            return None, JSONResponse(
                {"error": "unauthorized", "detail": err or "unauthorized"},
                status_code=401,
                headers={"WWW-Authenticate": _www_auth_401(), "Cache-Control": "no-store"},
            )
        return principal, None

    @app.get("/mcp", include_in_schema=False)
    async def mcp_get(request: Request):
        _principal, err_resp = _authenticate(request)
        if err_resp is not None:
            return err_resp
        return JSONResponse(
            {"error": "method_not_allowed", "detail": "Use POST /mcp for JSON-RPC requests."},
            status_code=405,
            headers={"Allow": "POST"},
        )

    @app.delete("/mcp", include_in_schema=False)
    async def mcp_delete(request: Request):
        _principal, err_resp = _authenticate(request)
        if err_resp is not None:
            return err_resp
        return Response(status_code=204)

    @app.post("/mcp", include_in_schema=False)
    async def mcp_post(request: Request):
        principal, err_resp = _authenticate(request)
        if err_resp is not None:
            return err_resp
        assert principal is not None

        try:
            body = await request.json()
        except Exception:
            return JSONResponse(
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
                status_code=400,
            )

        if not isinstance(body, dict) or body.get("jsonrpc") != "2.0" or not isinstance(body.get("method"), str):
            return JSONResponse(
                {"jsonrpc": "2.0", "id": body.get("id") if isinstance(body, dict) else None,
                 "error": {"code": -32600, "message": "Invalid Request"}},
                status_code=400,
            )

        method: str = body["method"]
        params = body.get("params") if isinstance(body.get("params"), dict) else {}
        req_id = body.get("id")
        is_notification = "id" not in body

        # Notifications return 202 Accepted with empty body per Streamable HTTP spec.
        if is_notification or method.startswith("notifications/"):
            return Response(status_code=202)

        def _ok(result: Any) -> JSONResponse:
            return JSONResponse(
                {"jsonrpc": "2.0", "id": req_id, "result": result},
                headers={"Cache-Control": "no-store"},
            )

        def _rpc_err(code: int, message: str, status_code: int = 200, headers: dict[str, str] | None = None) -> JSONResponse:
            hdrs = {"Cache-Control": "no-store"}
            if headers:
                hdrs.update(headers)
            return JSONResponse(
                {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}},
                status_code=status_code,
                headers=hdrs,
            )

        if method == "initialize":
            requested = str(params.get("protocolVersion") or "").strip()
            version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
            return _ok(
                {
                    "protocolVersion": version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    "instructions": SERVER_INSTRUCTIONS,
                }
            )

        if method == "ping":
            return _ok({})

        if method == "tools/list":
            allowed = [t for t in TOOL_SCHEMAS if scope_for_tool(t["name"]) in principal.scopes]
            return _ok({"tools": allowed})

        if method == "tools/call":
            tool_name = str(params.get("name") or "").strip()
            tool_args = params.get("arguments")
            if tool_args is None:
                tool_args = {}
            if not isinstance(tool_args, dict):
                return _rpc_err(-32602, "Tool arguments must be a JSON object.")

            known_names = {t["name"] for t in TOOL_SCHEMAS}
            if tool_name not in known_names:
                return _rpc_err(-32602, f"Unknown tool: {tool_name}")

            needed = scope_for_tool(tool_name)
            if needed not in principal.scopes:
                return _rpc_err(
                    -32003,
                    f"Insufficient scope: '{tool_name}' requires '{needed}'.",
                    status_code=403,
                    headers={"WWW-Authenticate": _www_auth_403(needed)},
                )

            try:
                result_data = _dispatch_tool(tool_name, tool_args)
            except ToolExecutionError as e:
                return _ok({"content": [{"type": "text", "text": str(e)}], "isError": True})
            except Exception as e:
                return _ok({"content": [{"type": "text", "text": f"Tool failed: {e}"}], "isError": True})

            return _ok({"content": [{"type": "text", "text": _to_json_text(result_data)}], "isError": False})

        return _rpc_err(-32601, f"Method not found: {method}")
