"""Tests for dual-auth (static scrypt bearer + OAuth 2.1) and the Streamable HTTP MCP server."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from arbiter import items as catalog
from arbiter.config import load_settings
from arbiter.db import open_session, upgrade
from arbiter.db.models import Observation, Run, SlotCheck
from arbiter.evaluate import evaluate_run
from arbiter.mcp_auth import GROCERY_READ, GROCERY_WRITE, hash_bearer_token
from arbiter.mcp_oauth import OAuthServer, StaticOAuthClient, _b64url_encode, revoke_all_oauth
from arbiter.mcp_server import READ_TOOLS, TOOL_SCHEMAS
from arbiter.web.app import create_app

PUBLIC_ORIGIN = "https://grocery.example.test"
CUSTOM_HOST = "grocery.example.test"
STATIC_TOKEN = "test-static-bearer-token-0123456789abcdef"


def _pkce_pair() -> tuple[str, str]:
    verifier = "a" * 64
    challenge = _b64url_encode(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def _seed_sample_data(db_path, cfg_path) -> tuple[int, int, int, int]:
    """Seed one product with Amazon + Walmart options, one completed run, and one slot check."""
    with open_session(db_path) as s:
        prod = catalog.add_product(
            s,
            catalog.ProductIn(name="Organic Blueberries", category="Produce", size_unit="oz"),
            [
                catalog.OptionIn(store="amazon", listing_id="B000BLUE01", size=Decimal("16"), qty=1, role="preferred"),
                catalog.OptionIn(store="walmart", listing_id="12345678", size=Decimal("16"), qty=1, role="preferred"),
            ],
        )
        a_opt = prod.preferred("amazon")
        w_opt = prod.preferred("walmart")
        assert a_opt is not None and w_opt is not None

        now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
        run = Run(started_at=now - timedelta(minutes=2), finished_at=now, trigger="export", status="completed")
        s.add(run)
        s.flush()
        s.add_all(
            [
                Observation(
                    run_id=run.id,
                    option_id=a_opt.id,
                    store="amazon",
                    available=True,
                    list_price=Decimal("4.00"),
                    parse_warnings=json.dumps(["Page size 18 oz differs from catalog 16 oz"]),
                ),
                Observation(
                    run_id=run.id,
                    option_id=w_opt.id,
                    store="walmart",
                    available=True,
                    list_price=Decimal("5.00"),
                ),
            ]
        )
        s.add(SlotCheck(checked_at=now, source="check", state="open", asin="B000BLUE01", detail="FREE delivery Today"))
        s.commit()
        evaluate_run(s, run.id, load_settings(cfg_path))
        return prod.id, a_opt.id, w_opt.id, run.id


@pytest.fixture
def mcp_env(tmp_path):
    db_path = tmp_path / "arbiter.db"
    cfg_path = tmp_path / "config.yaml"
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    cfg_path.write_text("cashback:\n  amazon: 0.05\n  walmart: 0.02625\n", encoding="utf-8")
    upgrade(db_path)
    prod_id, a_opt_id, w_opt_id, run_id = _seed_sample_data(db_path, cfg_path)

    signing_key = "s" * 48
    oauth = OAuthServer(
        public_url=PUBLIC_ORIGIN,
        signing_key=signing_key,
        store_path=data_dir / "oauth_store.json",
        static_client=StaticOAuthClient(
            client_id="static-client-1",
            client_secret_hash=hashlib.sha256(b"static-secret-1").hexdigest(),
            client_name="Static Fallback",
            redirect_uris=("https://client.example.test/cb",),
        ),
        dcr_max_clients=3,
        dcr_rate_limit_count=5,
    )
    app = create_app(
        db_path=db_path,
        config_path=cfg_path,
        data_dir=data_dir,
        allowed_hosts=["127.0.0.1", "localhost", CUSTOM_HOST],
        mcp_token_hash=hash_bearer_token(STATIC_TOKEN, n=1024),
        oauth_server=oauth,
    )
    client = TestClient(app, base_url=PUBLIC_ORIGIN)
    return {
        "client": client,
        "oauth": oauth,
        "db_path": db_path,
        "cfg_path": cfg_path,
        "data_dir": data_dir,
        "prod_id": prod_id,
        "a_opt_id": a_opt_id,
        "w_opt_id": w_opt_id,
        "run_id": run_id,
    }


def _mcp_rpc(client: TestClient, method: str, params: dict | None = None, *, token: str | None = STATIC_TOKEN, req_id=1):
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    payload = {"jsonrpc": "2.0", "method": method}
    if req_id is not None:
        payload["id"] = req_id
    if params is not None:
        payload["params"] = params
    return client.post("/mcp", json=payload, headers=headers)


def _call_tool(client: TestClient, name: str, arguments: dict | None = None, *, token: str = STATIC_TOKEN):
    resp = _mcp_rpc(client, "tools/call", {"name": name, "arguments": arguments or {}}, token=token)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "result" in body, body
    result = body["result"]
    text = result["content"][0]["text"]
    return result["isError"], (json.loads(text) if not result["isError"] else text)


def _run_oauth_flow(
    client: TestClient,
    *,
    scopes_to_approve: list[str] | None = None,
    requested_scope: str | None = "grocery:read grocery:write offline_access",
    client_name: str = "Test Gemini Client",
    auth_method: str = "none",
) -> dict:
    reg = client.post(
        "/oauth/register",
        json={
            "client_name": client_name,
            "redirect_uris": ["https://oauth-redirect.googleusercontent.com/r/test-app"],
            "token_endpoint_auth_method": auth_method,
        },
    )
    assert reg.status_code == 201, reg.text
    reg_data = reg.json()
    client_id = reg_data["client_id"]
    client_secret = reg_data.get("client_secret")
    redirect_uri = reg_data["redirect_uris"][0]
    verifier, challenge = _pkce_pair()

    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": "xyz123",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "resource": f"{PUBLIC_ORIGIN}/mcp",
    }
    if requested_scope is not None:
        params["scope"] = requested_scope

    auth_get = client.get("/oauth/authorize", params=params, follow_redirects=False)
    assert auth_get.status_code == 200, auth_get.text
    assert "Approve Grocery Price Arbiter MCP" in auth_get.text
    assert "oauth-redirect.googleusercontent.com" in auth_get.text
    # Ensure CSP does not set form-action 'self' (would break Edge/Chromium OAuth redirect).
    assert "form-action" not in auth_get.headers.get("content-security-policy", "")

    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', auth_get.text)
    assert m is not None
    csrf = m.group(1)

    scopes_list = scopes_to_approve if scopes_to_approve is not None else [GROCERY_READ, GROCERY_WRITE]
    auth_post = client.post(
        "/oauth/authorize",
        data={"csrf_token": csrf, "decision": "approve", "scope": scopes_list},
        follow_redirects=False,
    )
    assert auth_post.status_code == 302, auth_post.text
    loc = urlparse(auth_post.headers["location"])
    qs = parse_qs(loc.query)
    assert qs["state"] == ["xyz123"]
    code = qs["code"][0]

    token_form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": verifier,
        "client_id": client_id,
    }
    if client_secret:
        token_form["client_secret"] = client_secret
    tok = client.post("/oauth/token", data=token_form)
    assert tok.status_code == 200, tok.text
    return {
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri,
        "code": code,
        "verifier": verifier,
        **tok.json(),
    }


# ---- Auth & OAuth 2.1 verification checklist ---------------------------------------

def test_unauthenticated_mcp_returns_401_with_resource_metadata(mcp_env):
    client = mcp_env["client"]
    for method in ("POST", "GET", "DELETE"):
        resp = client.request(method, "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"} if method == "POST" else None)
        assert resp.status_code == 401
        www = resp.headers.get("www-authenticate", "")
        assert f'resource_metadata="{PUBLIC_ORIGIN}/.well-known/oauth-protected-resource"' in www
        assert "grocery:read" in www

    bad = _mcp_rpc(client, "ping", token="wrong-token")
    assert bad.status_code == 401

    # Duplicate Authorization header must be rejected
    dup = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        headers=[("authorization", f"Bearer {STATIC_TOKEN}"), ("authorization", f"Bearer {STATIC_TOKEN}")],
    )
    assert dup.status_code == 401


def test_static_bearer_protocol_and_transport(mcp_env):
    client = mcp_env["client"]
    init = _mcp_rpc(client, "initialize", {"protocolVersion": "2025-11-25"})
    assert init.status_code == 200
    assert init.json()["result"]["protocolVersion"] == "2025-11-25"
    assert init.json()["result"]["serverInfo"]["name"] == "grocery-price-arbiter"

    notif = _mcp_rpc(client, "notifications/initialized", req_id=None)
    assert notif.status_code == 202

    ping = _mcp_rpc(client, "ping")
    assert ping.status_code == 200 and ping.json()["result"] == {}

    get_resp = client.get("/mcp", headers={"Authorization": f"Bearer {STATIC_TOKEN}"})
    assert get_resp.status_code == 405
    assert get_resp.headers.get("allow") == "POST"

    del_resp = client.delete("/mcp", headers={"Authorization": f"Bearer {STATIC_TOKEN}"})
    assert del_resp.status_code == 204

    listed = _mcp_rpc(client, "tools/list").json()["result"]["tools"]
    names = {t["name"] for t in listed}
    assert names == {t["name"] for t in TOOL_SCHEMAS}
    # No browser-launching tools exposed
    assert "run_price_check" not in names
    assert "login" not in names


def test_oauth_discovery_metadata(mcp_env):
    client = mcp_env["client"]
    for path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"):
        r = client.get(path)
        assert r.status_code == 200
        body = r.json()
        assert body["resource"] == f"{PUBLIC_ORIGIN}/mcp"
        assert body["authorization_servers"] == [PUBLIC_ORIGIN]
        assert body["scopes_supported"] == [GROCERY_READ, GROCERY_WRITE]

    as_meta = client.get("/.well-known/oauth-authorization-server")
    assert as_meta.status_code == 200
    body = as_meta.json()
    assert body["issuer"] == PUBLIC_ORIGIN
    assert body["authorization_endpoint"] == f"{PUBLIC_ORIGIN}/oauth/authorize"
    assert body["token_endpoint"] == f"{PUBLIC_ORIGIN}/oauth/token"
    assert body["registration_endpoint"] == f"{PUBLIC_ORIGIN}/oauth/register"
    assert body["code_challenge_methods_supported"] == ["S256"]


def test_oauth_full_flow_pkce_refresh_rotation_and_reuse_revocation(mcp_env):
    client = mcp_env["client"]
    data_dir = mcp_env["data_dir"]
    flow = _run_oauth_flow(client)

    # Access token works on /mcp
    is_err, data = _call_tool(client, "list_items", token=flow["access_token"])
    assert not is_err
    assert data["count"] == 1

    # Refresh token is persisted SHA-256 hashed only, never plaintext
    store_text = (data_dir / "oauth_store.json").read_text(encoding="utf-8")
    assert flow["refresh_token"] not in store_text
    assert hashlib.sha256(flow["refresh_token"].encode("utf-8")).hexdigest() in store_text

    # Rotate refresh token
    rot = client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": flow["refresh_token"],
            "client_id": flow["client_id"],
        },
    )
    assert rot.status_code == 200, rot.text
    rot_data = rot.json()
    assert rot_data["refresh_token"] != flow["refresh_token"]
    assert _mcp_rpc(client, "ping", token=rot_data["access_token"]).status_code == 200

    # Reusing the old refresh token revokes the entire family (including the new access token)
    reuse = client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": flow["refresh_token"],
            "client_id": flow["client_id"],
        },
    )
    assert reuse.status_code == 400
    assert reuse.json()["error"] == "invalid_grant"
    assert _mcp_rpc(client, "ping", token=rot_data["access_token"]).status_code == 401


def test_oauth_code_replay_revokes_family_and_rejects_bad_pkce(mcp_env):
    client = mcp_env["client"]
    flow = _run_oauth_flow(client)
    assert _mcp_rpc(client, "ping", token=flow["access_token"]).status_code == 200

    # Replaying the used auth code revokes the issued family
    replay = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": flow["code"],
            "redirect_uri": flow["redirect_uri"],
            "code_verifier": flow["verifier"],
            "client_id": flow["client_id"],
        },
    )
    assert replay.status_code == 400
    assert _mcp_rpc(client, "ping", token=flow["access_token"]).status_code == 401

    # Plain PKCE rejected on /oauth/authorize
    r = client.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": flow["client_id"],
            "redirect_uri": flow["redirect_uri"],
            "code_challenge": "a" * 50,
            "code_challenge_method": "plain",
        },
        follow_redirects=False,
    )
    assert r.status_code == 302
    assert "error=invalid_request" in r.headers["location"]


def test_oauth_rejects_expired_wrong_audience_and_wrong_key_tokens(mcp_env):
    client = mcp_env["client"]
    oauth: OAuthServer = mcp_env["oauth"]

    # Expired token
    expired, _ = oauth._sign_access_token(
        client_id="c1",
        scopes=(GROCERY_READ,),
        family_id="fam1",
        now=int(time.time()) - 7200,
    )
    assert _mcp_rpc(client, "ping", token=expired).status_code == 401

    # Wrong audience token (signed with the right key)
    now = int(time.time())
    hdr = _b64url_encode(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    pld = _b64url_encode(
        json.dumps(
            {
                "iss": PUBLIC_ORIGIN,
                "sub": "owner",
                "aud": "https://other.example.test/mcp",
                "client_id": "c1",
                "scope": GROCERY_READ,
                "fam": "fam2",
                "jti": "j1",
                "iat": now,
                "exp": now + 3600,
            },
            separators=(",", ":"),
        ).encode()
    )
    sig = _b64url_encode(hmac.new(oauth._signing_key, f"{hdr}.{pld}".encode(), hashlib.sha256).digest())
    assert _mcp_rpc(client, "ping", token=f"{hdr}.{pld}.{sig}").status_code == 401

    # Revoke family directly
    valid, _ = oauth._sign_access_token(client_id="c1", scopes=(GROCERY_READ,), family_id="fam3")
    assert _mcp_rpc(client, "ping", token=valid).status_code == 200
    oauth.revoke_family("fam3")
    assert _mcp_rpc(client, "ping", token=valid).status_code == 401


def test_oauth_scope_enforcement_read_only_cannot_write(mcp_env):
    client = mcp_env["client"]
    flow = _run_oauth_flow(client, scopes_to_approve=[GROCERY_READ])

    # tools/list only includes read tools
    listed = _mcp_rpc(client, "tools/list", token=flow["access_token"]).json()["result"]["tools"]
    assert {t["name"] for t in listed} == set(READ_TOOLS)

    # Read tool succeeds
    is_err, _ = _call_tool(client, "get_settings", token=flow["access_token"])
    assert not is_err

    # Write tool rejected with 403 + insufficient_scope
    resp = _mcp_rpc(
        client,
        "tools/call",
        {"name": "add_item", "arguments": {"name": "Milk", "size_unit": "fl_oz"}},
        token=flow["access_token"],
    )
    assert resp.status_code == 403
    www = resp.headers.get("www-authenticate", "")
    assert 'error="insufficient_scope"' in www
    assert f'scope="{GROCERY_WRITE}"' in www


def test_oauth_static_client_and_dcr_limits(mcp_env):
    client = mcp_env["client"]
    verifier, challenge = _pkce_pair()
    auth_get = client.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": "static-client-1",
            "redirect_uri": "https://client.example.test/cb",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
        follow_redirects=False,
    )
    assert auth_get.status_code == 200
    csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', auth_get.text).group(1)
    auth_post = client.post(
        "/oauth/authorize",
        data={"csrf_token": csrf, "decision": "approve", "scope": [GROCERY_READ]},
        follow_redirects=False,
    )
    code = parse_qs(urlparse(auth_post.headers["location"]).query)["code"][0]

    # Wrong static secret fails with 401
    bad_tok = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": "https://client.example.test/cb",
            "code_verifier": verifier,
            "client_id": "static-client-1",
            "client_secret": "wrong",
        },
    )
    assert bad_tok.status_code == 401

    # Basic auth with right secret succeeds
    basic = base64.b64encode(b"static-client-1:static-secret-1").decode("ascii")
    ok_tok = client.post(
        "/oauth/token",
        headers={"Authorization": f"Basic {basic}"},
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": "https://client.example.test/cb",
            "code_verifier": verifier,
        },
    )
    assert ok_tok.status_code == 200

    # DCR cap (max 3 clients in fixture)
    for i in range(3):
        r = client.post("/oauth/register", json={"redirect_uris": [f"https://app{i}.example.test/cb"]})
        assert r.status_code == 201
    capped = client.post("/oauth/register", json={"redirect_uris": ["https://app4.example.test/cb"]})
    assert capped.status_code == 429


def test_revoke_all_oauth_helper(tmp_path):
    (tmp_path / "oauth_signing_key.txt").write_text("k" * 48, encoding="utf-8")
    (tmp_path / "oauth_store.json").write_text("{}", encoding="utf-8")
    removed = revoke_all_oauth(tmp_path)
    assert len(removed) == 2
    assert not (tmp_path / "oauth_signing_key.txt").exists()
    assert not (tmp_path / "oauth_store.json").exists()


# ---- MCP read & write tool end-to-end tests ----------------------------------------

def test_mcp_read_tools(mcp_env):
    client = mcp_env["client"]
    prod_id = mcp_env["prod_id"]
    run_id = mcp_env["run_id"]

    is_err, rv = _call_tool(client, "get_review")
    assert not is_err
    assert rv["run"]["id"] == run_id
    assert len(rv["rows"]) == 1
    assert rv["rows"][0]["winner"] == "amazon"
    assert len(rv["attention"]) == 1

    is_err, items = _call_tool(client, "list_items", {"search": "Blueberries"})
    assert not is_err and items["count"] == 1

    is_err, item = _call_tool(client, "get_item", {"item_id": prod_id})
    assert not is_err and item["item"]["name"] == "Organic Blueberries"
    assert len(item["recent_observations"]) == 2

    is_err, runs = _call_tool(client, "list_runs")
    assert not is_err and runs["runs"][0]["id"] == run_id

    is_err, run = _call_tool(client, "get_run", {"run_id": run_id})
    assert not is_err and run["run"]["id"] == run_id

    is_err, slots = _call_tool(client, "get_slots", {"days": 7})
    assert not is_err and slots["latest"]["state"] == "open"

    is_err, savings = _call_tool(client, "get_savings")
    assert not is_err and savings["total_saved"] == 0.0

    is_err, settings = _call_tool(client, "get_settings")
    assert not is_err and settings["cashback"]["amazon"] == "0.05"


def test_mcp_write_tools_catalog_cart_warnings_and_settings(mcp_env):
    client = mcp_env["client"]
    prod_id = mcp_env["prod_id"]
    a_opt_id = mcp_env["a_opt_id"]
    run_id = mcp_env["run_id"]

    # Add item + option + update + delete
    is_err, added = _call_tool(
        client,
        "add_item",
        {
            "name": "Greek Yogurt",
            "size_unit": "oz",
            "category": "Dairy",
            "amazon_listing": "B000YOGURT",
            "amazon_size": 32,
            "walmart_listing": "87654321",
            "walmart_size": 32,
        },
    )
    assert not is_err and added["created"] is True
    new_id = added["item"]["id"]

    is_err, updated = _call_tool(client, "update_item", {"item_id": new_id, "notes": "Plain nonfat"})
    assert not is_err and updated["item"]["notes"] == "Plain nonfat"

    is_err, opt_added = _call_tool(
        client,
        "add_option",
        {"item_id": new_id, "store": "amazon", "listing_id": "B000YOGU64", "size": 64, "role": "other"},
    )
    assert not is_err and opt_added["created"] is True
    new_opt_id = opt_added["option"]["id"]

    is_err, opt_upd = _call_tool(client, "update_option", {"option_id": new_opt_id, "qty": 2})
    assert not is_err and opt_upd["option"]["qty"] == 2

    # Delete option requires confirm=true
    is_err, _ = _call_tool(client, "delete_option", {"option_id": new_opt_id, "confirm": False})
    assert is_err is True
    is_err, opt_del = _call_tool(client, "delete_option", {"option_id": new_opt_id, "confirm": True})
    assert not is_err and opt_del["deleted"] is True

    is_err, _ = _call_tool(client, "delete_item", {"item_id": new_id, "confirm": False})
    assert is_err is True
    is_err, item_del = _call_tool(client, "delete_item", {"item_id": new_id, "confirm": True})
    assert not is_err and item_del["deleted"] is True

    # Preview cart plan -> save cart plan -> get cart plan -> mark added -> savings updates
    is_err, preview = _call_tool(client, "preview_cart_plan", {"run_id": run_id, "items": [{"item_id": prod_id, "qty": 2}]})
    assert not is_err and len(preview["lines"]) == 1 and preview["lines"][0]["qty"] == 2

    is_err, saved = _call_tool(client, "save_cart_plan", {"run_id": run_id, "items": [{"item_id": prod_id, "qty": 2}]})
    assert not is_err and saved["saved"] is True
    assert saved["pending_cart_urls"]["amazon"] is not None

    is_err, plan = _call_tool(client, "get_cart_plan", {"run_id": run_id})
    assert not is_err and plan["has_plan"] is True and plan["pending_counts"]["amazon"] == 1

    is_err, marked = _call_tool(client, "mark_cart_added", {"run_id": run_id, "store": "amazon"})
    assert not is_err and marked["marked"] == 1

    is_err, sav = _call_tool(client, "get_savings")
    assert not is_err and sav["total_saved"] > 0

    # Ignore & unignore warning
    msg = "Page size 18 oz differs from catalog 16 oz"
    is_err, ig = _call_tool(client, "ignore_warning", {"option_id": a_opt_id, "message": msg})
    assert not is_err and ig["added"] is True
    is_err, rv_after = _call_tool(client, "get_review", {"run_id": run_id})
    assert not is_err and len(rv_after["attention"]) == 0 and rv_after["ignored_warnings_count"] == 1

    is_err, unig = _call_tool(client, "unignore_warning", {"option_id": a_opt_id, "message": msg})
    assert not is_err and unig["removed"] == 1

    # Update settings & reevaluate
    is_err, upd_s = _call_tool(client, "update_settings", {"changes": {"minimums": {"amazon": 30}}, "reevaluate": False})
    assert not is_err and "minimums.amazon" in upd_s["changed"]

    is_err, reev = _call_tool(client, "reevaluate_runs", {"run_id": run_id})
    assert not is_err and reev["reevaluated_runs"] == [run_id]
