"""Dual-auth helpers for the MCP endpoint: scrypt static bearer + Windows Credential Manager."""
from __future__ import annotations

import ctypes
import hashlib
import hmac
import os
import secrets
import sys
from ctypes import wintypes
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from arbiter.mcp_oauth import OAuthServer

GROCERY_READ = "grocery:read"
GROCERY_WRITE = "grocery:write"
ALL_GROCERY_SCOPES: frozenset[str] = frozenset({GROCERY_READ, GROCERY_WRITE})

DEFAULT_CREDENTIAL_TARGET = "grocery-mcp:token-hash"
DEFAULT_CREDENTIAL_USER = "token-hash"
MAX_SCRYPT_MEM = 64 * 1024 * 1024  # 64 MiB

CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2


@dataclass(frozen=True)
class AuthPrincipal:
    kind: str  # "static_bearer" | "oauth"
    scopes: frozenset[str]
    client_id: str | None = None


@dataclass(frozen=True)
class ParsedScryptHash:
    n: int
    r: int
    p: int
    salt: bytes
    derived_key: bytes


def hash_bearer_token(token: str, *, n: int = 16384, r: int = 8, p: int = 1) -> str:
    """Create a `scrypt$<n>$<r>$<p>$<salt-hex>$<key-hex>` hash for a static bearer token."""
    if not token:
        raise ValueError("Bearer token must not be empty.")
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        token.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        maxmem=MAX_SCRYPT_MEM,
        dklen=32,
    )
    return f"scrypt${n}${r}${p}${salt.hex()}${derived.hex()}"


def parse_scrypt_hash(token_hash: str) -> ParsedScryptHash:
    """Parse and validate a `scrypt$<n>$<r>$<p>$<salt-hex>$<key-hex>` hash."""
    if not isinstance(token_hash, str):
        raise ValueError("Token hash must be a string.")
    parts = token_hash.strip().split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        raise ValueError("Invalid token hash format; expected scrypt$<n>$<r>$<p>$<salt>$<key>.")
    try:
        n = int(parts[1])
        r = int(parts[2])
        p = int(parts[3])
        salt = bytes.fromhex(parts[4])
        derived_key = bytes.fromhex(parts[5])
    except ValueError as exc:
        raise ValueError("Malformed scrypt parameters or hex fields.") from exc

    if n < 1024 or (n & (n - 1)) != 0 or r < 1 or p < 1:
        raise ValueError("Invalid scrypt cost parameters.")
    if len(salt) < 8 or len(derived_key) < 16:
        raise ValueError("Scrypt salt or derived key is too short.")

    try:
        hashlib.scrypt(
            b"startup-probe",
            salt=salt,
            n=n,
            r=r,
            p=p,
            maxmem=MAX_SCRYPT_MEM,
            dklen=len(derived_key),
        )
    except ValueError as exc:
        raise ValueError(f"Scrypt parameters exceed safety limits: {exc}") from exc

    return ParsedScryptHash(n=n, r=r, p=p, salt=salt, derived_key=derived_key)


def verify_bearer_token(candidate: str, parsed: ParsedScryptHash) -> bool:
    """Constant-time verification of a bearer token against a parsed scrypt hash."""
    if not candidate:
        return False
    derived = hashlib.scrypt(
        candidate.encode("utf-8"),
        salt=parsed.salt,
        n=parsed.n,
        r=parsed.r,
        p=parsed.p,
        maxmem=MAX_SCRYPT_MEM,
        dklen=len(parsed.derived_key),
    )
    return hmac.compare_digest(derived, parsed.derived_key)


def parse_authorization_header(value: str | None) -> str | None:
    """Extract bearer token from an Authorization header (case-insensitive scheme)."""
    if not value:
        return None
    parts = value.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token if token else None


def resolve_auth_principal(
    auth_headers: list[str],
    parsed_hash: ParsedScryptHash | None,
    oauth_server: OAuthServer | None,
) -> tuple[AuthPrincipal | None, str | None]:
    """Verify either an OAuth 2.1 JWT access token or the static scrypt bearer token.

    Rejects duplicate Authorization headers. Returns (principal, None) on success or
    (None, detail) on failure.
    """
    if len(auth_headers) > 1:
        return None, "duplicate Authorization header"
    token = parse_authorization_header(auth_headers[0] if auth_headers else None)
    if token is None:
        return None, "missing or malformed Authorization header"

    if oauth_server is not None and token.count(".") == 2:
        verified = oauth_server.verify_access_token(token)
        if verified is not None:
            return (
                AuthPrincipal(
                    kind="oauth",
                    scopes=verified.scopes,
                    client_id=verified.client_id,
                ),
                None,
            )

    if parsed_hash is not None and verify_bearer_token(token, parsed_hash):
        return (
            AuthPrincipal(
                kind="static_bearer",
                scopes=ALL_GROCERY_SCOPES,
                client_id=None,
            ),
            None,
        )

    return None, "invalid token"


# ---- Windows Credential Manager (advapi32, zero extra dependencies) ----------------

class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


class _CREDENTIALW(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", _FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


def read_generic_credential_secret(target_name: str = DEFAULT_CREDENTIAL_TARGET) -> str | None:
    """Read a Generic Credential password from Windows Credential Manager (UTF-16LE)."""
    if sys.platform != "win32":
        return None
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi32.CredReadW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.POINTER(_CREDENTIALW)),
    ]
    advapi32.CredReadW.restype = wintypes.BOOL
    advapi32.CredFree.argtypes = [ctypes.c_void_p]
    advapi32.CredFree.restype = None

    cred_ptr = ctypes.POINTER(_CREDENTIALW)()
    if not advapi32.CredReadW(target_name, CRED_TYPE_GENERIC, 0, ctypes.byref(cred_ptr)):
        return None
    try:
        cred = cred_ptr.contents
        size = int(cred.CredentialBlobSize)
        if not cred.CredentialBlob or size <= 0:
            return ""
        raw = bytes(cred.CredentialBlob[:size])
        return raw.decode("utf-16-le")
    finally:
        advapi32.CredFree(cred_ptr)


def write_generic_credential_secret(
    secret_value: str,
    *,
    target_name: str = DEFAULT_CREDENTIAL_TARGET,
    user_name: str = DEFAULT_CREDENTIAL_USER,
) -> None:
    """Write a Generic Credential password to Windows Credential Manager (UTF-16LE)."""
    if sys.platform != "win32":
        raise RuntimeError("Windows Credential Manager is only available on Windows.")
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi32.CredWriteW.argtypes = [ctypes.POINTER(_CREDENTIALW), wintypes.DWORD]
    advapi32.CredWriteW.restype = wintypes.BOOL

    blob_bytes = secret_value.encode("utf-16-le")
    buf = (ctypes.c_ubyte * len(blob_bytes)).from_buffer_copy(blob_bytes)
    cred = _CREDENTIALW(
        Flags=0,
        Type=CRED_TYPE_GENERIC,
        TargetName=target_name,
        Comment=None,
        LastWritten=_FILETIME(0, 0),
        CredentialBlobSize=len(blob_bytes),
        CredentialBlob=buf,
        Persist=CRED_PERSIST_LOCAL_MACHINE,
        AttributeCount=0,
        Attributes=None,
        TargetAlias=None,
        UserName=user_name,
    )
    if not advapi32.CredWriteW(ctypes.byref(cred), 0):
        err = ctypes.get_last_error()
        raise OSError(f"CredWriteW failed with Win32 error {err}.")


def load_static_token_hash(target_name: str = DEFAULT_CREDENTIAL_TARGET) -> ParsedScryptHash | None:
    """Load and validate the static bearer token scrypt hash from env or Credential Manager."""
    raw = os.environ.get("ARBITER_MCP_TOKEN_HASH", "").strip()
    if not raw:
        raw = (read_generic_credential_secret(target_name) or "").strip()
    if not raw:
        return None
    return parse_scrypt_hash(raw)


def mint_static_token(target_name: str = DEFAULT_CREDENTIAL_TARGET) -> str:
    """Generate a new static bearer token, store its scrypt hash in Credential Manager, and return the plaintext."""
    token = secrets.token_urlsafe(32)
    token_hash = hash_bearer_token(token)
    write_generic_credential_secret(token_hash, target_name=target_name)
    return token
