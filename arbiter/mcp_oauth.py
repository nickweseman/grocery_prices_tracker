"""OAuth 2.1 Authorization Server + Protected Resource Metadata for Grocery Price Arbiter MCP.

Supports:
- RFC 9728 Protected Resource Metadata (`/.well-known/oauth-protected-resource` and `.../mcp`)
- RFC 8414 Authorization Server Metadata (`/.well-known/oauth-authorization-server`)
- RFC 7591 Dynamic Client Registration (`POST /oauth/register`, rate-limited & capped)
- Optional pre-configured static `client_id` / `client_secret` fallback
- OAuth 2.1 Authorization Code + PKCE (`S256`) on `/oauth/authorize` (protected externally by
  whole-host Cloudflare Access Nick-only One-time PIN + CSRF-protected consent form)
- Least-privilege scopes (`grocery:read`, `grocery:write`) enforced server-side
- Audience-bound HS256 JWT access tokens (`aud` = canonical MCP resource URL)
- Rotating refresh tokens persisted SHA-256 hashed only, with family-wide reuse revocation
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import os
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote_plus, urlencode, urlparse

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from arbiter.config import DATA_DIR
from arbiter.mcp_auth import GROCERY_READ, GROCERY_WRITE

SUPPORTED_SCOPES: tuple[str, ...] = (GROCERY_READ, GROCERY_WRITE)
SUPPORTED_SCOPES_SET: frozenset[str] = frozenset(SUPPORTED_SCOPES)
DEFAULT_SCOPES: tuple[str, ...] = (GROCERY_READ, GROCERY_WRITE)
# Clients (e.g. Gemini) may request `offline_access` alongside resource scopes.
ACCEPTED_SCOPES_SET: frozenset[str] = SUPPORTED_SCOPES_SET | {"offline_access"}

ACCESS_TOKEN_TTL_SECONDS = 3600  # 1 hour
REFRESH_TOKEN_TTL_SECONDS = 30 * 24 * 3600  # 30 days
AUTH_CODE_TTL_SECONDS = 300  # 5 minutes
CSRF_TOKEN_TTL_SECONDS = 600  # 10 minutes

DEFAULT_DCR_MAX_CLIENTS = 25
DEFAULT_DCR_RATE_LIMIT_COUNT = 10
DEFAULT_DCR_RATE_LIMIT_WINDOW_SECONDS = 3600


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(segment: str) -> bytes:
    padding = "=" * ((4 - len(segment) % 4) % 4)
    return base64.urlsafe_b64decode(segment + padding)


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _is_valid_redirect_uri(uri: str) -> bool:
    """Allow only https:// URIs or loopback http:// (127.0.0.1 / localhost) without fragments."""
    if not isinstance(uri, str) or not uri or len(uri) > 2048:
        return False
    parsed = urlparse(uri)
    if parsed.fragment:
        return False
    if parsed.scheme == "https" and bool(parsed.netloc):
        return True
    if parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost"):
        return True
    return False


def load_public_url(data_dir: str | Path = DATA_DIR) -> str | None:
    """Load canonical public origin (e.g. `https://example.com`) from env or git-ignored file.

    Returns None if not configured (OAuth disabled; static bearer continues unchanged).
    Raises ValueError if configured with an invalid URL.
    """
    raw = os.environ.get("ARBITER_PUBLIC_URL", "").strip()
    if not raw:
        resolved = Path(data_dir) / "public_url.txt"
        if not resolved.is_file():
            return None
        for line in resolved.read_text(encoding="utf-8-sig").splitlines():
            stripped = line.split("#", 1)[0].strip()
            if stripped:
                raw = stripped
                break
        if not raw:
            return None

    normalized = raw.rstrip("/")
    parsed = urlparse(normalized)
    if parsed.scheme not in ("https", "http") or not parsed.netloc or parsed.path or parsed.query or parsed.fragment:
        raise ValueError(
            "Invalid public URL: expected bare origin like 'https://example.com' with no path or query."
        )
    if parsed.scheme == "http" and parsed.hostname not in ("127.0.0.1", "localhost"):
        raise ValueError("Invalid public URL: non-loopback origins must use https://.")
    return normalized


def load_or_create_signing_key(data_dir: str | Path = DATA_DIR) -> str:
    """Load OAuth HS256 signing key from env or git-ignored file, creating one if absent."""
    env_key = os.environ.get("ARBITER_OAUTH_SIGNING_KEY", "").strip()
    if env_key:
        if len(env_key) < 32:
            raise ValueError("ARBITER_OAUTH_SIGNING_KEY must be at least 32 characters.")
        return env_key

    resolved = Path(data_dir) / "oauth_signing_key.txt"
    if resolved.is_file():
        key = resolved.read_text(encoding="utf-8").strip()
        if len(key) < 32:
            raise ValueError(f"OAuth signing key in '{resolved}' is too short (minimum 32 chars).")
        return key

    resolved.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_urlsafe(48)
    tmp = resolved.with_suffix(".tmp")
    tmp.write_text(key + "\n", encoding="utf-8")
    os.replace(tmp, resolved)
    return key


@dataclass(frozen=True)
class StaticOAuthClient:
    client_id: str
    client_secret_hash: str | None
    client_name: str = "Configured OAuth Client"
    redirect_uris: tuple[str, ...] = ()  # Empty means any valid https/loopback redirect URI


def load_static_client(data_dir: str | Path = DATA_DIR) -> StaticOAuthClient | None:
    """Optionally load a pre-configured static OAuth client from env or git-ignored JSON."""
    env_id = os.environ.get("ARBITER_OAUTH_CLIENT_ID", "").strip()
    env_secret = os.environ.get("ARBITER_OAUTH_CLIENT_SECRET", "").strip()
    if env_id:
        raw_redirects = os.environ.get("ARBITER_OAUTH_REDIRECT_URIS", "").strip()
        redirects = tuple(u.strip() for u in raw_redirects.split(",") if u.strip())
        for uri in redirects:
            if not _is_valid_redirect_uri(uri):
                raise ValueError(f"Invalid redirect URI in ARBITER_OAUTH_REDIRECT_URIS: {uri}")
        return StaticOAuthClient(
            client_id=env_id,
            client_secret_hash=_sha256_hex(env_secret) if env_secret else None,
            redirect_uris=redirects,
        )

    resolved = Path(data_dir) / "oauth_static_client.json"
    if not resolved.is_file():
        return None
    data = json.loads(resolved.read_text(encoding="utf-8"))
    cid = str(data.get("client_id", "")).strip()
    if not cid:
        raise ValueError(f"Static OAuth client file '{resolved}' is missing 'client_id'.")
    secret_hash = str(data.get("client_secret_hash", "")).strip()
    raw_secret = str(data.get("client_secret", "")).strip()
    if not secret_hash and raw_secret:
        secret_hash = _sha256_hex(raw_secret)
    redirects = tuple(str(u).strip() for u in data.get("redirect_uris", []) if str(u).strip())
    for uri in redirects:
        if not _is_valid_redirect_uri(uri):
            raise ValueError(f"Invalid redirect URI in '{resolved}': {uri}")
    return StaticOAuthClient(
        client_id=cid,
        client_secret_hash=secret_hash or None,
        client_name=str(data.get("client_name", "Configured OAuth Client")).strip() or "Configured OAuth Client",
        redirect_uris=redirects,
    )


def revoke_all_oauth(data_dir: str | Path = DATA_DIR) -> list[str]:
    """Delete OAuth signing key and token/client store so all OAuth grants die on next restart."""
    removed: list[str] = []
    base = Path(data_dir)
    for name in ("oauth_signing_key.txt", "oauth_store.json"):
        p = base / name
        if p.is_file():
            p.unlink()
            removed.append(str(p))
    return removed


@dataclass(frozen=True)
class VerifiedOAuthToken:
    subject: str
    client_id: str
    scopes: frozenset[str]
    audience: str
    family_id: str
    jti: str
    expires_at: int


class OAuthServer:
    """Self-contained OAuth 2.1 Authorization Server + Resource Metadata provider."""

    def __init__(
        self,
        *,
        public_url: str,
        signing_key: str,
        store_path: str | Path | None = None,
        static_client: StaticOAuthClient | None = None,
        dcr_max_clients: int = DEFAULT_DCR_MAX_CLIENTS,
        dcr_rate_limit_count: int = DEFAULT_DCR_RATE_LIMIT_COUNT,
        dcr_rate_limit_window: int = DEFAULT_DCR_RATE_LIMIT_WINDOW_SECONDS,
        access_token_ttl: int = ACCESS_TOKEN_TTL_SECONDS,
        refresh_token_ttl: int = REFRESH_TOKEN_TTL_SECONDS,
    ) -> None:
        self.issuer = public_url.rstrip("/")
        self.resource = f"{self.issuer}/mcp"
        self.resource_metadata_url = f"{self.issuer}/.well-known/oauth-protected-resource"
        self._signing_key = signing_key.encode("utf-8")
        self._store_path = Path(store_path) if store_path is not None else DATA_DIR / "oauth_store.json"
        self._static_client = static_client
        self._dcr_max_clients = dcr_max_clients
        self._dcr_rate_limit_count = dcr_rate_limit_count
        self._dcr_rate_limit_window = dcr_rate_limit_window
        self._access_token_ttl = access_token_ttl
        self._refresh_token_ttl = refresh_token_ttl

        self._lock = threading.Lock()
        self._clients: dict[str, dict[str, Any]] = {}
        self._refresh_tokens: dict[str, dict[str, Any]] = {}
        self._revoked_families: set[str] = set()
        self._auth_codes: dict[str, dict[str, Any]] = {}
        self._csrf_tokens: dict[str, dict[str, Any]] = {}
        self._dcr_timestamps: list[float] = []

        self._load_store()

    # ---- persistent store ----------------------------------------------------------

    def _load_store(self) -> None:
        if not self._store_path.is_file():
            return
        try:
            data = json.loads(self._store_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(data.get("clients"), dict):
            self._clients = data["clients"]
        if isinstance(data.get("refresh_tokens"), dict):
            self._refresh_tokens = data["refresh_tokens"]
        if isinstance(data.get("revoked_families"), list):
            self._revoked_families = {str(x) for x in data["revoked_families"]}

    def _save_store_locked(self) -> None:
        self._store_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "clients": self._clients,
            "refresh_tokens": self._refresh_tokens,
            "revoked_families": sorted(self._revoked_families),
        }
        tmp = self._store_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, self._store_path)

    # ---- JWT signing & verification ------------------------------------------------

    def _sign_access_token(
        self,
        *,
        client_id: str,
        scopes: tuple[str, ...],
        family_id: str,
        now: int | None = None,
    ) -> tuple[str, int]:
        issued_at = int(time.time()) if now is None else now
        expires_at = issued_at + self._access_token_ttl
        header = {"alg": "HS256", "typ": "JWT"}
        payload = {
            "iss": self.issuer,
            "sub": "owner",
            "aud": self.resource,
            "client_id": client_id,
            "scope": " ".join(scopes),
            "fam": family_id,
            "jti": secrets.token_urlsafe(16),
            "iat": issued_at,
            "exp": expires_at,
        }
        header_b64 = _b64url_encode(json.dumps(header, separators=(",", ":"), sort_keys=True).encode("utf-8"))
        payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
        sig = hmac.new(self._signing_key, signing_input, hashlib.sha256).digest()
        token = f"{header_b64}.{payload_b64}.{_b64url_encode(sig)}"
        return token, self._access_token_ttl

    def verify_access_token(self, token: str, *, now: int | None = None) -> VerifiedOAuthToken | None:
        """Verify an OAuth JWT access token: signature, iss, aud, exp, revocation, scopes."""
        parts = token.split(".")
        if len(parts) != 3:
            return None
        header_b64, payload_b64, sig_b64 = parts
        try:
            header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
            if not isinstance(header, dict) or header.get("alg") != "HS256":
                return None
            expected_sig = hmac.new(
                self._signing_key,
                f"{header_b64}.{payload_b64}".encode("ascii"),
                hashlib.sha256,
            ).digest()
            actual_sig = _b64url_decode(sig_b64)
            if not hmac.compare_digest(expected_sig, actual_sig):
                return None
            payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
            if not isinstance(payload, dict):
                return None
        except Exception:
            return None

        current_time = int(time.time()) if now is None else now
        if payload.get("iss") != self.issuer:
            return None
        if payload.get("aud") != self.resource:
            return None
        exp = payload.get("exp")
        if not isinstance(exp, int) or exp <= current_time:
            return None
        family_id = str(payload.get("fam", ""))
        if not family_id:
            return None
        with self._lock:
            if family_id in self._revoked_families:
                return None

        raw_scope = str(payload.get("scope", "")).strip()
        all_scopes = frozenset(s for s in raw_scope.split() if s)
        resource_scopes = all_scopes & SUPPORTED_SCOPES_SET
        if not resource_scopes or not all_scopes.issubset(ACCEPTED_SCOPES_SET):
            return None

        return VerifiedOAuthToken(
            subject=str(payload.get("sub", "")),
            client_id=str(payload.get("client_id", "")),
            scopes=resource_scopes,
            audience=self.resource,
            family_id=family_id,
            jti=str(payload.get("jti", "")),
            expires_at=exp,
        )

    def revoke_family(self, family_id: str) -> None:
        with self._lock:
            self._revoke_family_locked(family_id)
            self._save_store_locked()

    def _revoke_family_locked(self, family_id: str) -> None:
        self._revoked_families.add(family_id)
        for rec in self._refresh_tokens.values():
            if rec.get("family_id") == family_id:
                rec["revoked"] = True

    # ---- client lookup & validation ------------------------------------------------

    def _get_client_locked(self, client_id: str) -> dict[str, Any] | None:
        if self._static_client and hmac.compare_digest(client_id, self._static_client.client_id):
            return {
                "client_id": self._static_client.client_id,
                "client_name": self._static_client.client_name,
                "redirect_uris": list(self._static_client.redirect_uris),
                "client_secret_hash": self._static_client.client_secret_hash,
                "token_endpoint_auth_method": (
                    "client_secret_post" if self._static_client.client_secret_hash else "none"
                ),
                "is_static": True,
            }
        return self._clients.get(client_id)

    @staticmethod
    def _redirect_uri_allowed(client: dict[str, Any], redirect_uri: str) -> bool:
        if not _is_valid_redirect_uri(redirect_uri):
            return False
        registered = client.get("redirect_uris") or []
        if client.get("is_static") and not registered:
            return True
        return redirect_uri in registered

    @staticmethod
    def _parse_scopes(raw_scope: str | None) -> tuple[str, ...] | None:
        if raw_scope is None or not raw_scope.strip():
            return DEFAULT_SCOPES
        requested = [s for s in raw_scope.strip().split() if s]
        if not requested:
            return DEFAULT_SCOPES
        if any(s not in ACCEPTED_SCOPES_SET for s in requested):
            return None
        resource_scopes = tuple(s for s in SUPPORTED_SCOPES if s in requested)
        if not resource_scopes:
            # e.g. client asked only for `offline_access`
            return DEFAULT_SCOPES
        return resource_scopes

    def _normalize_resource(self, raw_resource: str | None) -> str | None:
        if not raw_resource or not raw_resource.strip():
            return self.resource
        candidate = raw_resource.strip().rstrip("/")
        if candidate in (self.resource, self.issuer):
            return self.resource
        return None

    # ---- HTTP handlers -------------------------------------------------------------

    async def protected_resource_metadata(self, _request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "resource": self.resource,
                "authorization_servers": [self.issuer],
                "scopes_supported": list(SUPPORTED_SCOPES),
                "bearer_methods_supported": ["header"],
            },
            headers={"Cache-Control": "no-store"},
        )

    async def authorization_server_metadata(self, _request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "issuer": self.issuer,
                "authorization_endpoint": f"{self.issuer}/oauth/authorize",
                "token_endpoint": f"{self.issuer}/oauth/token",
                "registration_endpoint": f"{self.issuer}/oauth/register",
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": [
                    "none",
                    "client_secret_post",
                    "client_secret_basic",
                ],
                "scopes_supported": list(SUPPORTED_SCOPES),
            },
            headers={"Cache-Control": "no-store"},
        )

    async def register_client(self, request: Request) -> JSONResponse:
        """RFC 7591 Dynamic Client Registration (rate-limited & capped; grants no access)."""
        now = time.time()
        with self._lock:
            cutoff = now - self._dcr_rate_limit_window
            self._dcr_timestamps = [t for t in self._dcr_timestamps if t >= cutoff]
            if len(self._dcr_timestamps) >= self._dcr_rate_limit_count:
                return JSONResponse(
                    {"error": "too_many_requests", "error_description": "DCR rate limit exceeded."},
                    status_code=429,
                    headers={"Cache-Control": "no-store"},
                )
            if len(self._clients) >= self._dcr_max_clients:
                return JSONResponse(
                    {
                        "error": "invalid_client_metadata",
                        "error_description": "Maximum registered OAuth clients reached.",
                    },
                    status_code=429,
                    headers={"Cache-Control": "no-store"},
                )

        try:
            body = await request.json()
        except Exception:
            return JSONResponse(
                {"error": "invalid_client_metadata", "error_description": "Body must be JSON."},
                status_code=400,
            )
        if not isinstance(body, dict):
            return JSONResponse(
                {"error": "invalid_client_metadata", "error_description": "Body must be a JSON object."},
                status_code=400,
            )

        redirect_uris = body.get("redirect_uris")
        if (
            not isinstance(redirect_uris, list)
            or not redirect_uris
            or len(redirect_uris) > 10
            or not all(_is_valid_redirect_uri(u) for u in redirect_uris)
        ):
            return JSONResponse(
                {
                    "error": "invalid_redirect_uri",
                    "error_description": "redirect_uris must be a non-empty list of valid https:// or loopback URIs.",
                },
                status_code=400,
            )

        auth_method = str(body.get("token_endpoint_auth_method", "none")).strip()
        if auth_method not in ("none", "client_secret_post", "client_secret_basic"):
            return JSONResponse(
                {
                    "error": "invalid_client_metadata",
                    "error_description": "Unsupported token_endpoint_auth_method.",
                },
                status_code=400,
            )

        client_name = str(body.get("client_name", "MCP OAuth Client")).strip()[:120] or "MCP OAuth Client"
        client_id = f"dcr_{secrets.token_urlsafe(18)}"
        client_secret: str | None = None
        client_secret_hash: str | None = None
        if auth_method != "none":
            client_secret = secrets.token_urlsafe(32)
            client_secret_hash = _sha256_hex(client_secret)

        record = {
            "client_id": client_id,
            "client_name": client_name,
            "redirect_uris": list(redirect_uris),
            "token_endpoint_auth_method": auth_method,
            "client_secret_hash": client_secret_hash,
            "created_at": int(now),
        }

        with self._lock:
            if len(self._clients) >= self._dcr_max_clients:
                return JSONResponse(
                    {
                        "error": "invalid_client_metadata",
                        "error_description": "Maximum registered OAuth clients reached.",
                    },
                    status_code=429,
                )
            self._dcr_timestamps.append(now)
            self._clients[client_id] = record
            self._save_store_locked()

        resp: dict[str, Any] = {
            "client_id": client_id,
            "client_id_issued_at": int(now),
            "client_name": client_name,
            "redirect_uris": list(redirect_uris),
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": auth_method,
        }
        if client_secret is not None:
            resp["client_secret"] = client_secret
            resp["client_secret_expires_at"] = 0

        return JSONResponse(resp, status_code=201, headers={"Cache-Control": "no-store"})

    async def authorize_get(self, request: Request) -> Response:
        """Render CSRF-protected consent form (protected externally by Cloudflare Access PIN)."""
        q = request.query_params
        response_type = q.get("response_type", "")
        client_id = q.get("client_id", "").strip()
        redirect_uri = q.get("redirect_uri", "").strip()
        state = q.get("state", "")
        code_challenge = q.get("code_challenge", "").strip()
        code_challenge_method = q.get("code_challenge_method", "").strip()
        raw_scope = q.get("scope")
        raw_resource = q.get("resource")

        with self._lock:
            client = self._get_client_locked(client_id)

        if client is None:
            return HTMLResponse("Invalid client_id.", status_code=400)
        if not self._redirect_uri_allowed(client, redirect_uri):
            return HTMLResponse("Invalid redirect_uri.", status_code=400)

        def _error_redirect(error: str, description: str) -> RedirectResponse:
            params: dict[str, str] = {"error": error, "error_description": description}
            if state:
                params["state"] = state
            sep = "&" if "?" in redirect_uri else "?"
            return RedirectResponse(f"{redirect_uri}{sep}{urlencode(params)}", status_code=302)

        if response_type != "code":
            return _error_redirect("unsupported_response_type", "Only response_type=code is supported.")
        if code_challenge_method != "S256" or len(code_challenge) < 43:
            return _error_redirect("invalid_request", "PKCE S256 code_challenge is required.")

        scopes = self._parse_scopes(raw_scope)
        if scopes is None:
            return _error_redirect(
                "invalid_scope",
                f"Requested scope must be a subset of: {' '.join(SUPPORTED_SCOPES)}.",
            )

        resource = self._normalize_resource(raw_resource)
        if resource is None:
            return _error_redirect("invalid_target", "Requested resource does not match this MCP server.")

        csrf_token = secrets.token_urlsafe(32)
        now = int(time.time())
        with self._lock:
            self._prune_ephemeral_locked(now)
            self._csrf_tokens[csrf_token] = {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "state": state,
                "code_challenge": code_challenge,
                "scopes": list(scopes),
                "resource": resource,
                "expires_at": now + CSRF_TOKEN_TTL_SECONDS,
            }

        escaped_name = html.escape(client.get("client_name", client_id))
        escaped_id = html.escape(client_id)
        escaped_resource = html.escape(resource)
        escaped_redirect_host = html.escape(urlparse(redirect_uri).netloc or redirect_uri)
        scope_items = []
        for s in scopes:
            desc = (
                "Read reviews, items, price history, runs, cart plans, savings, slots, and settings"
                if s == GROCERY_READ
                else "Add/edit/delete items & options, save/mark cart plans, ignore warnings, and update settings"
            )
            scope_items.append(
                f'<label style="display:block;margin:8px 0;">'
                f'<input type="checkbox" name="scope" value="{html.escape(s)}" checked> '
                f'<strong>{html.escape(s)}</strong> — {html.escape(desc)}</label>'
            )

        page = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light only">
<title>Approve Grocery Price Arbiter MCP</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif; max-width: 520px; margin: 48px auto; padding: 0 16px; color: #111; }}
  .card {{ border: 1px solid #d0d7de; border-radius: 10px; padding: 24px; }}
  .muted {{ color: #57606a; font-size: 0.9rem; }}
  .actions {{ margin-top: 20px; display: flex; gap: 12px; }}
  button {{ padding: 10px 18px; border-radius: 6px; border: 1px solid #d0d7de; cursor: pointer; font-size: 1rem; }}
  button.approve {{ background: #1f6feb; color: #fff; border-color: #1f6feb; }}
</style>
</head>
<body>
<div class="card">
  <h2>Approve Grocery Price Arbiter MCP</h2>
  <p><strong>Client:</strong> {escaped_name} <span class="muted">({escaped_id})</span></p>
  <p class="muted"><strong>Resource:</strong> {escaped_resource}</p>
  <p class="muted"><strong>Redirect host:</strong> {escaped_redirect_host}</p>
  <form method="post" action="/oauth/authorize">
    <input type="hidden" name="csrf_token" value="{html.escape(csrf_token)}">
    <p><strong>Permissions to grant:</strong></p>
    {"".join(scope_items)}
    <div class="actions">
      <button class="approve" type="submit" name="decision" value="approve">Approve</button>
      <button type="submit" name="decision" value="deny">Deny</button>
    </div>
  </form>
</div>
</body>
</html>"""
        return HTMLResponse(
            page,
            headers={
                "Cache-Control": "no-store",
                "X-Frame-Options": "DENY",
                # Omit `form-action 'self'` because Chromium/Edge enforces form-action on
                # the 302 redirect target (e.g. https://oauth-redirect.googleusercontent.com/...).
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
            },
        )

    async def authorize_post(self, request: Request) -> Response:
        """Process consent form approval/denial and issue a single-use PKCE auth code."""
        form = await request.form()
        csrf_token = str(form.get("csrf_token", "")).strip()
        decision = str(form.get("decision", "")).strip()
        now = int(time.time())

        with self._lock:
            pending = self._csrf_tokens.pop(csrf_token, None)
        if not pending or pending["expires_at"] <= now:
            return HTMLResponse(
                "Authorization session expired or invalid. Please restart sign-in.",
                status_code=400,
            )

        redirect_uri: str = pending["redirect_uri"]
        state: str = pending["state"]
        sep = "&" if "?" in redirect_uri else "?"

        if decision != "approve":
            params: dict[str, str] = {"error": "access_denied", "error_description": "User denied authorization."}
            if state:
                params["state"] = state
            return RedirectResponse(f"{redirect_uri}{sep}{urlencode(params)}", status_code=302)

        selected_raw = [str(v).strip() for v in form.getlist("scope") if str(v).strip()]
        requested_set = set(pending["scopes"])
        granted = tuple(s for s in SUPPORTED_SCOPES if s in selected_raw and s in requested_set)
        if not granted:
            params = {"error": "invalid_scope", "error_description": "No valid scopes selected."}
            if state:
                params["state"] = state
            return RedirectResponse(f"{redirect_uri}{sep}{urlencode(params)}", status_code=302)

        code = secrets.token_urlsafe(32)
        with self._lock:
            self._auth_codes[_sha256_hex(code)] = {
                "client_id": pending["client_id"],
                "redirect_uri": redirect_uri,
                "code_challenge": pending["code_challenge"],
                "scopes": list(granted),
                "resource": pending["resource"],
                "expires_at": now + AUTH_CODE_TTL_SECONDS,
                "used": False,
                "family_id": None,
            }

        params = {"code": code}
        if state:
            params["state"] = state
        return RedirectResponse(f"{redirect_uri}{sep}{urlencode(params)}", status_code=302)

    async def token_endpoint(self, request: Request) -> JSONResponse:
        """Exchange authorization_code or refresh_token for audience-bound JWT + rotated refresh token."""
        form = await request.form()
        grant_type = str(form.get("grant_type", "")).strip()

        client_id, client_secret = self._extract_client_credentials(request, form)
        if not client_id:
            return self._token_error("invalid_client", "Missing client_id.", status_code=401)

        with self._lock:
            client = self._get_client_locked(client_id)
        if client is None:
            return self._token_error("invalid_client", "Unknown client_id.", status_code=401)

        expected_secret_hash = client.get("client_secret_hash")
        if expected_secret_hash:
            if not client_secret or not hmac.compare_digest(_sha256_hex(client_secret), expected_secret_hash):
                return self._token_error("invalid_client", "Invalid client_secret.", status_code=401)

        if grant_type == "authorization_code":
            return self._handle_auth_code_grant(client_id, form)
        if grant_type == "refresh_token":
            return self._handle_refresh_token_grant(client_id, form)
        return self._token_error("unsupported_grant_type", "Supported grants: authorization_code, refresh_token.")

    def _handle_auth_code_grant(self, client_id: str, form: Any) -> JSONResponse:
        code = str(form.get("code", "")).strip()
        redirect_uri = str(form.get("redirect_uri", "")).strip()
        code_verifier = str(form.get("code_verifier", "")).strip()
        raw_resource = form.get("resource")
        if raw_resource is not None and self._normalize_resource(str(raw_resource)) is None:
            return self._token_error("invalid_target", "Requested resource does not match this MCP server.")

        if not code or not code_verifier:
            return self._token_error("invalid_request", "Missing code or code_verifier.")

        now = int(time.time())
        code_hash = _sha256_hex(code)
        with self._lock:
            record = self._auth_codes.get(code_hash)
            if not record or record["expires_at"] <= now:
                return self._token_error("invalid_grant", "Authorization code is invalid or expired.")
            if record["used"]:
                # Code replay: revoke the token family issued from this code.
                if record.get("family_id"):
                    self._revoke_family_locked(record["family_id"])
                    self._save_store_locked()
                return self._token_error("invalid_grant", "Authorization code has already been used.")
            if record["client_id"] != client_id or record["redirect_uri"] != redirect_uri:
                return self._token_error("invalid_grant", "Authorization code client_id or redirect_uri mismatch.")

            try:
                verifier_bytes = code_verifier.encode("ascii")
            except UnicodeEncodeError:
                return self._token_error("invalid_grant", "PKCE code_verifier contains invalid characters.")
            computed_challenge = _b64url_encode(hashlib.sha256(verifier_bytes).digest())
            if not hmac.compare_digest(computed_challenge, record["code_challenge"]):
                return self._token_error("invalid_grant", "PKCE code_verifier verification failed.")

            family_id = secrets.token_urlsafe(16)
            record["used"] = True
            record["family_id"] = family_id
            scopes = tuple(record["scopes"])
            refresh_token = secrets.token_urlsafe(40)
            self._refresh_tokens[_sha256_hex(refresh_token)] = {
                "family_id": family_id,
                "client_id": client_id,
                "scopes": list(scopes),
                "resource": record["resource"],
                "issued_at": now,
                "expires_at": now + self._refresh_token_ttl,
                "used": False,
                "revoked": False,
            }
            self._save_store_locked()

        access_token, expires_in = self._sign_access_token(
            client_id=client_id,
            scopes=scopes,
            family_id=family_id,
            now=now,
        )
        return JSONResponse(
            {
                "access_token": access_token,
                "token_type": "Bearer",
                "expires_in": expires_in,
                "refresh_token": refresh_token,
                "scope": " ".join(scopes),
            },
            headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
        )

    def _handle_refresh_token_grant(self, client_id: str, form: Any) -> JSONResponse:
        raw_refresh = str(form.get("refresh_token", "")).strip()
        if not raw_refresh:
            return self._token_error("invalid_request", "Missing refresh_token.")

        now = int(time.time())
        token_hash = _sha256_hex(raw_refresh)
        with self._lock:
            rec = self._refresh_tokens.get(token_hash)
            if not rec:
                return self._token_error("invalid_grant", "Invalid refresh_token.")

            family_id = str(rec["family_id"])
            if rec["used"] or rec["revoked"] or family_id in self._revoked_families:
                self._revoke_family_locked(family_id)
                self._save_store_locked()
                return self._token_error("invalid_grant", "Refresh token reuse detected; session family revoked.")
            if rec["client_id"] != client_id:
                self._revoke_family_locked(family_id)
                self._save_store_locked()
                return self._token_error("invalid_grant", "Refresh token client mismatch; session family revoked.")
            if rec["expires_at"] <= now:
                rec["revoked"] = True
                self._save_store_locked()
                return self._token_error("invalid_grant", "Refresh token expired.")

            rec["used"] = True
            scopes = tuple(rec["scopes"])
            new_refresh = secrets.token_urlsafe(40)
            self._refresh_tokens[_sha256_hex(new_refresh)] = {
                "family_id": family_id,
                "client_id": client_id,
                "scopes": list(scopes),
                "resource": rec["resource"],
                "issued_at": now,
                "expires_at": now + self._refresh_token_ttl,
                "used": False,
                "revoked": False,
            }
            self._save_store_locked()

        access_token, expires_in = self._sign_access_token(
            client_id=client_id,
            scopes=scopes,
            family_id=family_id,
            now=now,
        )
        return JSONResponse(
            {
                "access_token": access_token,
                "token_type": "Bearer",
                "expires_in": expires_in,
                "refresh_token": new_refresh,
                "scope": " ".join(scopes),
            },
            headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
        )

    @staticmethod
    def _extract_client_credentials(request: Request, form: Any) -> tuple[str | None, str | None]:
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("basic "):
            try:
                decoded = base64.b64decode(auth[6:].strip()).decode("utf-8")
                cid, csec = decoded.split(":", 1)
                return unquote_plus(cid), unquote_plus(csec)
            except Exception:
                return None, None
        cid = str(form.get("client_id", "")).strip() or None
        csec = str(form.get("client_secret", "")).strip() or None
        return cid, csec

    @staticmethod
    def _token_error(error: str, description: str, *, status_code: int = 400) -> JSONResponse:
        return JSONResponse(
            {"error": error, "error_description": description},
            status_code=status_code,
            headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
        )

    def _prune_ephemeral_locked(self, now: int) -> None:
        self._csrf_tokens = {k: v for k, v in self._csrf_tokens.items() if v["expires_at"] > now}
        self._auth_codes = {k: v for k, v in self._auth_codes.items() if v["expires_at"] > now}
