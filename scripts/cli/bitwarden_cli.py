"""Native Python Bitwarden / Vaultwarden client for oooconf.

Replaces the external `bw` CLI binary with a pure-Python HTTPS + cryptography client
backed by OS keyring persistence (with atomic `0600` file fallback) and automatic
token refresh, while preserving the public `bitwarden_cli` seam for callers.
"""

from __future__ import annotations

import base64
import copy
import getpass
import hashlib
import json
import os
import shutil
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from bitwarden_crypto import (
    BitwardenCryptoError,
    KdfConfig,
    SymmetricKey,
    decrypt_cipher,
    decrypt_org_keys,
    decrypt_private_key,
    decrypt_symmetric_key,
    derive_master_key,
    derive_master_password_hash,
    encrypt_cipher,
    get_ci,
    parse_kdf_config,
    stretch_master_key,
)
from bitwarden_store import (
    BitwardenState,
    clear_state,
    load_state,
    save_state,
)
from private_files import ensure_private_directory, write_private_atomic

BW_TIMEOUT_SECONDS = 30
SESSION_RELATIVE_PATH = Path(".config/ooodnakov/local/bw-session")
REFERENCE_PREFIX = "bw://item/"
_TOKEN_EXPIRY_LEEWAY_SECONDS = 60
_USER_AGENT = "oooconf-bitwarden-client/1.0"
_CLIENT_NAME = "cli"
_CLIENT_VERSION = "2026.10.1"

_OFFICIAL_CLOUD_ENDPOINTS: dict[str, tuple[str, str]] = {
    "vault.bitwarden.com": ("https://identity.bitwarden.com", "https://api.bitwarden.com"),
    "bitwarden.com": ("https://identity.bitwarden.com", "https://api.bitwarden.com"),
    "www.bitwarden.com": ("https://identity.bitwarden.com", "https://api.bitwarden.com"),
    "vault.bitwarden.eu": ("https://identity.bitwarden.eu", "https://api.bitwarden.eu"),
    "bitwarden.eu": ("https://identity.bitwarden.eu", "https://api.bitwarden.eu"),
    "www.bitwarden.eu": ("https://identity.bitwarden.eu", "https://api.bitwarden.eu"),
}

_TWO_FACTOR_PROVIDER_NAMES: dict[str, str] = {
    "0": "Authenticator app (TOTP)",
    "1": "Email",
    "2": "Duo",
    "3": "YubiKey",
    "4": "U2F",
    "7": "WebAuthn",
}

# Ephemeral in-memory cache for headless BW_CLIENTID/BW_CLIENTSECRET/BW_PASSWORD flows.
_EPHEMERAL_CACHE: dict[tuple[str, str, str], BitwardenState] = {}


class BitwardenError(RuntimeError):
    """A Bitwarden/Vaultwarden operation failed, is unauthenticated, or returned unusable data."""


class BitwardenUnavailable(BitwardenError):
    """Raised when an unavailable Bitwarden backend is explicitly requested."""


class BitwardenTimeout(BitwardenError):
    """A Bitwarden/Vaultwarden HTTP request exceeded BW_TIMEOUT_SECONDS."""


def which_bw() -> str | None:
    """Return the resolved external `bw` executable path if installed, or None.

    The native Python client does not require the external `bw` binary; this helper
    is retained only for backwards compatibility.
    """
    return shutil.which("bw")


def require_cli() -> None:
    """Legacy no-op: the native Python client does not require the external `bw` binary."""


def _device_type() -> str:
    if sys.platform == "win32":
        return "25"  # WindowsCLI
    if sys.platform == "darwin":
        return "24"  # MacOsCLI
    return "23"  # LinuxCLI


def _xdg_data_home(env: Mapping[str, str] | None = None) -> Path:
    if os.name == "nt":
        return Path.home() / ".local/share"
    source = env if env is not None else os.environ
    xdg_data = source.get("XDG_DATA_HOME", "").strip()
    return Path(xdg_data).expanduser() if xdg_data else Path.home() / ".local/share"


def _read_first_config_line(path: Path) -> str:
    if not path.is_file():
        return ""
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if line and not line.startswith("#"):
            return line
    return ""


def resolve_server_url(env: dict[str, str] | None = None, state: BitwardenState | None = None) -> str:
    """Resolve Bitwarden/Vaultwarden server URL from env, persisted state, or local config files."""
    source = env if env is not None else os.environ
    env_server = source.get("OOODNAKOV_BW_SERVER", "").strip().rstrip("/")
    if env_server:
        return env_server

    if state is not None and state.server_url:
        return state.server_url.strip().rstrip("/")

    candidates = (
        _xdg_data_home(source) / "ooodnakov-config" / "bw-server",
        Path.home() / ".config/ooodnakov/local/bw-server",
    )
    for candidate in candidates:
        value = _read_first_config_line(candidate).rstrip("/")
        if value:
            return value
    return ""


def resolve_endpoints(server_url: str) -> tuple[str, str]:
    """Map a Bitwarden cloud or self-hosted Vaultwarden URL to `(identity_base, api_base)`."""
    cleaned = server_url.strip().rstrip("/")
    if not cleaned:
        raise BitwardenError("Bitwarden server URL is empty.")
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise BitwardenError(f"Invalid Bitwarden server URL: {server_url!r}. Expected http:// or https:// URL.")
    host = (parsed.hostname or "").lower()
    if host in _OFFICIAL_CLOUD_ENDPOINTS and not parsed.path and parsed.port is None:
        return _OFFICIAL_CLOUD_ENDPOINTS[host]
    return f"{cleaned}/identity", f"{cleaned}/api"


def _extract_error_message(status_code: int, payload: Any) -> str:
    """Extract a concise, secret-safe error description from an HTTP error response."""
    if isinstance(payload, dict):
        for key in ("error_description", "Message", "message"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return f"HTTP {status_code}: {val.strip()}"
        err_model = payload.get("ErrorModel") or payload.get("errorModel")
        if isinstance(err_model, dict):
            msg = err_model.get("Message") or err_model.get("message")
            if isinstance(msg, str) and msg.strip():
                return f"HTTP {status_code}: {msg.strip()}"
        err_code = payload.get("error")
        if isinstance(err_code, str) and err_code.strip():
            return f"HTTP {status_code}: {err_code.strip()}"
    return f"HTTP {status_code}"


def _http_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
    form_body: dict[str, str] | None = None,
    allow_http_errors: bool = False,
) -> tuple[int, Any]:
    """Perform an HTTPS/HTTP request using stdlib `urllib.request`."""
    req_headers: dict[str, str] = {
        "User-Agent": _USER_AGENT,
        "Accept": "application/json",
        "Bitwarden-Client-Name": _CLIENT_NAME,
        "Bitwarden-Client-Version": _CLIENT_VERSION,
    }
    if headers:
        req_headers.update(headers)

    data: bytes | None = None
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        req_headers["Content-Type"] = "application/json; charset=utf-8"
    elif form_body is not None:
        data = urllib.parse.urlencode(form_body).encode("utf-8")
        req_headers["Content-Type"] = "application/x-www-form-urlencoded; charset=utf-8"

    if not url.lower().startswith(("https://", "http://")):
        raise BitwardenError(f"Unsupported Bitwarden URL scheme: {url}")

    request = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    context = ssl.create_default_context() if url.lower().startswith("https://") else None

    try:
        with urllib.request.urlopen(request, timeout=BW_TIMEOUT_SECONDS, context=context) as response:  # nosec B310
            status_code = int(response.status)
            raw = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        status_code = int(exc.code)
        try:
            raw = exc.read().decode("utf-8", errors="replace")
        except Exception:
            raw = ""
        parsed: Any = None
        if raw.strip():
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = None
        if allow_http_errors:
            return status_code, parsed
        raise BitwardenError(_extract_error_message(status_code, parsed)) from None
    except TimeoutError as exc:
        raise BitwardenTimeout(f"Bitwarden request timed out after {BW_TIMEOUT_SECONDS}s") from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise BitwardenTimeout(f"Bitwarden request timed out after {BW_TIMEOUT_SECONDS}s") from exc
        raise BitwardenError(f"Failed to connect to Bitwarden server: {exc.reason}") from None

    if not raw.strip():
        return status_code, None
    try:
        return status_code, json.loads(raw)
    except json.JSONDecodeError as exc:
        raise BitwardenError("Bitwarden server returned invalid JSON") from exc


def prelogin(server_url: str, email: str) -> KdfConfig:
    """Query `/identity/accounts/prelogin` for KDF settings."""
    identity_base, _ = resolve_endpoints(server_url)
    _, payload = _http_request(
        "POST",
        f"{identity_base}/accounts/prelogin",
        json_body={"email": email.strip().lower()},
    )
    if not isinstance(payload, dict):
        raise BitwardenError("Bitwarden prelogin returned an unexpected response.")
    try:
        return parse_kdf_config(payload)
    except BitwardenCryptoError as exc:
        raise BitwardenError(str(exc)) from exc


def _token_client_credentials(
    server_url: str,
    client_id: str,
    client_secret: str,
    device_identifier: str,
) -> dict[str, Any]:
    identity_base, _ = resolve_endpoints(server_url)
    _, payload = _http_request(
        "POST",
        f"{identity_base}/connect/token",
        headers={"Device-Type": _device_type()},
        form_body={
            "grant_type": "client_credentials",
            "scope": "api",
            "client_id": client_id,
            "client_secret": client_secret,
            "deviceType": _device_type(),
            "deviceIdentifier": device_identifier,
            "deviceName": "oooconf",
        },
    )
    if not isinstance(payload, dict) or not payload.get("access_token"):
        raise BitwardenError("Bitwarden API key authentication did not return an access token.")
    return payload


def _token_password(
    server_url: str,
    email: str,
    master_password_hash: str,
    device_identifier: str,
    *,
    two_factor_provider: int | None = None,
    two_factor_token: str | None = None,
    two_factor_remember: bool = True,
) -> tuple[int, Any]:
    identity_base, _ = resolve_endpoints(server_url)
    normalized_email = email.strip().lower()
    auth_email = base64.urlsafe_b64encode(normalized_email.encode("utf-8")).decode("ascii").rstrip("=")
    form: dict[str, str] = {
        "grant_type": "password",
        "username": normalized_email,
        "password": master_password_hash,
        "scope": "api offline_access",
        "client_id": "cli",
        "deviceType": _device_type(),
        "deviceIdentifier": device_identifier,
        "deviceName": "oooconf",
    }
    if two_factor_provider is not None and two_factor_token is not None:
        form["twoFactorProvider"] = str(two_factor_provider)
        form["twoFactorToken"] = two_factor_token
        form["twoFactorRemember"] = "1" if two_factor_remember else "0"

    return _http_request(
        "POST",
        f"{identity_base}/connect/token",
        headers={
            "Device-Type": _device_type(),
            "Auth-Email": auth_email,
        },
        form_body=form,
        allow_http_errors=True,
    )


def _token_refresh(server_url: str, refresh_token: str) -> dict[str, Any]:
    identity_base, _ = resolve_endpoints(server_url)
    _, payload = _http_request(
        "POST",
        f"{identity_base}/connect/token",
        headers={"Device-Type": _device_type()},
        form_body={
            "grant_type": "refresh_token",
            "client_id": "cli",
            "refresh_token": refresh_token,
        },
    )
    if not isinstance(payload, dict) or not payload.get("access_token"):
        raise BitwardenError("Bitwarden token refresh did not return an access token.")
    return payload


def _fetch_profile(server_url: str, access_token: str) -> dict[str, Any]:
    _, api_base = resolve_endpoints(server_url)
    _, payload = _http_request(
        "GET",
        f"{api_base}/accounts/profile",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    if not isinstance(payload, dict):
        raise BitwardenError("Bitwarden profile endpoint returned an unexpected response.")
    return payload


def _apply_token_response(state: BitwardenState, token_resp: dict[str, Any]) -> None:
    access_token = token_resp.get("access_token")
    if isinstance(access_token, str) and access_token:
        state.access_token = access_token
    expires_in = token_resp.get("expires_in")
    if expires_in is not None:
        try:
            state.expires_at = time.time() + float(expires_in)
        except (TypeError, ValueError):
            state.expires_at = time.time() + 3600.0
    else:
        state.expires_at = time.time() + 3600.0

    refresh_tok = token_resp.get("refresh_token")
    if isinstance(refresh_tok, str) and refresh_tok:
        state.refresh_token = refresh_tok

    enc_key = get_ci(token_resp, "Key", "key")
    if isinstance(enc_key, str) and enc_key:
        state.enc_key = enc_key

    enc_priv = get_ci(token_resp, "PrivateKey", "privateKey")
    if isinstance(enc_priv, str) and enc_priv:
        state.enc_private_key = enc_priv

    raw_kdf = get_ci(token_resp, "Kdf", "kdf")
    raw_iter = get_ci(token_resp, "KdfIterations", "kdfIterations")
    if raw_kdf is not None and raw_iter is not None:
        try:
            cfg = parse_kdf_config(token_resp)
        except BitwardenCryptoError:
            # Incomplete/malformed KDF fields in token response; prelogin() will supply them.
            cfg = None
        if cfg is not None:
            state.kdf = cfg.kdf
            state.kdf_iterations = cfg.iterations
            state.kdf_memory = cfg.memory
            state.kdf_parallelism = cfg.parallelism


def _apply_profile(state: BitwardenState, profile: dict[str, Any]) -> bool:
    """Update state from a `/api/accounts/profile` or `/api/sync` profile dict.

    Returns True if any persisted field changed.
    """
    changed = False
    email = get_ci(profile, "email", "Email")
    if isinstance(email, str) and email and state.email != email:
        state.email = email
        changed = True

    enc_key = get_ci(profile, "key", "Key")
    if isinstance(enc_key, str) and enc_key and state.enc_key != enc_key:
        state.enc_key = enc_key
        changed = True

    enc_priv = get_ci(profile, "privateKey", "PrivateKey")
    if isinstance(enc_priv, str) and enc_priv and state.enc_private_key != enc_priv:
        state.enc_private_key = enc_priv
        changed = True

    orgs = get_ci(profile, "organizations", "Organizations")
    if isinstance(orgs, list):
        new_enc_orgs: dict[str, str] = {}
        for org in orgs:
            if not isinstance(org, dict):
                continue
            oid = get_ci(org, "id", "Id")
            okey = get_ci(org, "key", "Key")
            if oid and okey:
                new_enc_orgs[str(oid)] = str(okey)
        if new_enc_orgs != state.enc_org_keys:
            state.enc_org_keys = new_enc_orgs
            changed = True
        # Decrypt any newly discovered org keys if we already have the private key.
        if state.private_key and new_enc_orgs:
            try:
                priv_der = base64.b64decode(state.private_key)
                decrypted_orgs = decrypt_org_keys(orgs, priv_der)
                mapped = {oid: sym.to_b64() for oid, sym in decrypted_orgs.items()}
                if mapped != state.org_keys:
                    state.org_keys = mapped
                    changed = True
            except (BitwardenCryptoError, ValueError):
                pass
    return changed


def _ensure_kdf_metadata(state: BitwardenState) -> None:
    if state.kdf is not None and state.kdf_iterations is not None:
        return
    if not state.email:
        raise BitwardenError("Bitwarden account email is unavailable; cannot fetch KDF settings.")
    cfg = prelogin(state.server_url, state.email)
    state.kdf = cfg.kdf
    state.kdf_iterations = cfg.iterations
    state.kdf_memory = cfg.memory
    state.kdf_parallelism = cfg.parallelism


def _unlock_state_with_master_key(state: BitwardenState, master_key: bytes) -> SymmetricKey:
    if not state.enc_key:
        raise BitwardenError("Bitwarden account encrypted symmetric key is missing.")
    try:
        stretched = stretch_master_key(master_key)
        user_key = decrypt_symmetric_key(state.enc_key, stretched)
    except BitwardenCryptoError as exc:
        raise BitwardenError(f"Failed to unlock Bitwarden vault (check master password): {exc}") from None

    state.symmetric_key = user_key.to_b64()
    if state.enc_private_key:
        try:
            priv_der = decrypt_private_key(state.enc_private_key, user_key)
            state.private_key = base64.b64encode(priv_der).decode("ascii")
            if state.enc_org_keys:
                orgs_list = [{"id": oid, "key": okey} for oid, okey in state.enc_org_keys.items()]
                org_map = decrypt_org_keys(orgs_list, priv_der)
                state.org_keys = {oid: sym.to_b64() for oid, sym in org_map.items()}
        except BitwardenCryptoError as exc:
            raise BitwardenError(f"Failed to decrypt Bitwarden private/organization keys: {exc}") from None
    return user_key


def _unlock_state_with_password(state: BitwardenState, password: str) -> SymmetricKey:
    _ensure_kdf_metadata(state)
    assert state.email is not None
    assert state.kdf is not None
    assert state.kdf_iterations is not None
    cfg = KdfConfig(
        kdf=state.kdf,
        iterations=state.kdf_iterations,
        memory=state.kdf_memory,
        parallelism=state.kdf_parallelism,
    )
    try:
        master_key = derive_master_key(password, state.email, cfg)
    except BitwardenCryptoError as exc:
        raise BitwardenError(str(exc)) from None
    return _unlock_state_with_master_key(state, master_key)


def _unlock_state_with_session_key(state: BitwardenState, session_b64: str) -> SymmetricKey:
    try:
        user_key = SymmetricKey.from_b64(session_b64)
    except BitwardenCryptoError as exc:
        raise BitwardenError(f"Invalid BW_SESSION key: {exc}") from None
    state.symmetric_key = user_key.to_b64()
    if state.enc_private_key and not state.private_key:
        try:
            priv_der = decrypt_private_key(state.enc_private_key, user_key)
            state.private_key = base64.b64encode(priv_der).decode("ascii")
            if state.enc_org_keys:
                orgs_list = [{"id": oid, "key": okey} for oid, okey in state.enc_org_keys.items()]
                org_map = decrypt_org_keys(orgs_list, priv_der)
                state.org_keys = {oid: sym.to_b64() for oid, sym in org_map.items()}
        except BitwardenCryptoError:
            pass
    return user_key


def _extract_keys(state: BitwardenState) -> tuple[SymmetricKey, dict[str, SymmetricKey]]:
    if not state.symmetric_key:
        raise BitwardenError("Bitwarden vault is locked. Run `oooconf secrets unlock` first.")
    try:
        user_key = SymmetricKey.from_b64(state.symmetric_key)
        org_keys = {oid: SymmetricKey.from_b64(b64_key) for oid, b64_key in state.org_keys.items()}
    except BitwardenCryptoError as exc:
        raise BitwardenError(f"Stored Bitwarden key is corrupted: {exc}") from None
    return user_key, org_keys


def _token_needs_refresh(state: BitwardenState) -> bool:
    if not state.access_token:
        return True
    if state.expires_at is None:
        return False
    return time.time() + _TOKEN_EXPIRY_LEEWAY_SECONDS >= state.expires_at


def _refresh_access_token(state: BitwardenState, *, persist: bool, env: dict[str, str]) -> str:
    if state.client_id and state.client_secret:
        token_resp = _token_client_credentials(
            state.server_url,
            state.client_id,
            state.client_secret,
            state.device_identifier,
        )
    elif state.refresh_token:
        token_resp = _token_refresh(state.server_url, state.refresh_token)
    else:
        raise BitwardenError("Bitwarden access token expired and cannot be refreshed. Run `oooconf secrets login`.")

    _apply_token_response(state, token_resp)
    if persist:
        save_state(state, env=env)
    assert state.access_token is not None
    return state.access_token


def _api_request(
    state: BitwardenState,
    method: str,
    path: str,
    *,
    json_body: dict[str, Any] | None = None,
    persist: bool,
    env: dict[str, str],
) -> Any:
    _, api_base = resolve_endpoints(state.server_url)
    url = f"{api_base}{path}"

    if _token_needs_refresh(state):
        _refresh_access_token(state, persist=persist, env=env)

    assert state.access_token is not None
    status_code, payload = _http_request(
        method,
        url,
        headers={"Authorization": f"Bearer {state.access_token}"},
        json_body=json_body,
        allow_http_errors=True,
    )

    if status_code == 401:
        _refresh_access_token(state, persist=persist, env=env)
        assert state.access_token is not None
        status_code, payload = _http_request(
            method,
            url,
            headers={"Authorization": f"Bearer {state.access_token}"},
            json_body=json_body,
            allow_http_errors=True,
        )

    if status_code < 200 or status_code >= 300:
        raise BitwardenError(_extract_error_message(status_code, payload))
    return payload


def _authenticate_headless(env: dict[str, str], stored: BitwardenState | None) -> BitwardenState:
    client_id = env["BW_CLIENTID"]
    client_secret = env["BW_CLIENTSECRET"]
    password = env["BW_PASSWORD"]
    server_url = resolve_server_url(env, stored)
    if not server_url:
        raise BitwardenError(
            "No Bitwarden/Vaultwarden server URL is configured. Set `OOODNAKOV_BW_SERVER` "
            "or configure `~/.config/ooodnakov/local/bw-server`."
        )

    secret_digest = hashlib.sha256(f"{client_secret}\x00{password}".encode()).hexdigest()
    cache_key = (server_url, client_id, secret_digest)
    cached = _EPHEMERAL_CACHE.get(cache_key)
    if cached is not None and cached.is_unlocked:
        return cached

    state = BitwardenState(
        server_url=server_url,
        auth_method="apikey",
        client_id=client_id,
        client_secret=client_secret,
    )
    token_resp = _token_client_credentials(server_url, client_id, client_secret, state.device_identifier)
    _apply_token_response(state, token_resp)
    assert state.access_token is not None
    profile = _fetch_profile(server_url, state.access_token)
    _apply_profile(state, profile)
    _unlock_state_with_password(state, password)
    _EPHEMERAL_CACHE[cache_key] = state
    return state


def _stored_unlocked_matches_server(stored: BitwardenState | None, env_map: Mapping[str, str]) -> bool:
    if stored is None or not stored.is_unlocked:
        return False
    env_server = (env_map.get("OOODNAKOV_BW_SERVER") or "").strip().rstrip("/")
    return not env_server or env_server == stored.server_url.rstrip("/")


def _has_headless_env(env_map: Mapping[str, str]) -> bool:
    return bool(env_map.get("BW_CLIENTID") and env_map.get("BW_CLIENTSECRET") and env_map.get("BW_PASSWORD"))


def _resolve_unlocked_state(env: dict[str, str] | None = None) -> tuple[BitwardenState, bool]:
    """Return `(unlocked_state, should_persist)` for API operations."""
    env_map = dict(env if env is not None else os.environ)
    stored, _ = load_state(env_map)

    if _stored_unlocked_matches_server(stored, env_map):
        assert stored is not None
        return stored, True

    if _has_headless_env(env_map):
        return _authenticate_headless(env_map, stored), False

    if stored is None or not stored.is_authenticated:
        raise BitwardenError(
            "Bitwarden is not logged in. Run `oooconf secrets login` first, "
            "or set BW_CLIENTID, BW_CLIENTSECRET, and BW_PASSWORD for headless auto-auth."
        )

    if stored.is_unlocked:
        return stored, True

    session_tok = env_map.get("BW_SESSION") or read_session()
    if session_tok:
        ephemeral = copy.deepcopy(stored)
        _unlock_state_with_session_key(ephemeral, session_tok)
        return ephemeral, False

    if env_map.get("BW_PASSWORD"):
        ephemeral = copy.deepcopy(stored)
        if not ephemeral.enc_key or not ephemeral.email:
            profile = _api_request(ephemeral, "GET", "/accounts/profile", persist=False, env=env_map)
            if isinstance(profile, dict):
                _apply_profile(ephemeral, profile)
        _unlock_state_with_password(ephemeral, env_map["BW_PASSWORD"])
        return ephemeral, False

    raise BitwardenError(
        "Bitwarden vault is locked. Run `oooconf secrets unlock` first, "
        "or set BW_PASSWORD / BW_CLIENTID / BW_CLIENTSECRET."
    )


def _sync_raw(state: BitwardenState, *, persist: bool, env: dict[str, str]) -> dict[str, Any]:
    payload = _api_request(state, "GET", "/sync", persist=persist, env=env)
    if not isinstance(payload, dict):
        raise BitwardenError("Bitwarden sync endpoint returned an unexpected response.")
    profile = get_ci(payload, "profile", "Profile")
    if isinstance(profile, dict):
        changed = _apply_profile(state, profile)
        if changed and persist:
            save_state(state, env=env)
    return payload


# ---------------------------------------------------------------------------
# Legacy session-file helpers (kept for backwards compatibility)
# ---------------------------------------------------------------------------


def session_path() -> Path:
    return Path.home() / SESSION_RELATIVE_PATH


def read_session() -> str | None:
    path = session_path()
    if not path.exists():
        return None
    return path.read_text(encoding="utf-8").strip() or None


def write_session(token: str) -> Path:
    path = session_path()
    ensure_private_directory(path.parent)
    write_private_atomic(path, token + "\n")
    return path


def clear_session() -> None:
    path = session_path()
    if path.exists():
        path.unlink()


def session_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Copy an environment with BW_SESSION populated from the legacy session file if present."""
    env = dict(base if base is not None else os.environ)
    if not env.get("BW_SESSION"):
        session = read_session()
        if session:
            env["BW_SESSION"] = session
    return env


def ensure_session(env: dict[str, str]) -> None:
    """Ensure the vault can be accessed (unlocked in store, via BW_SESSION, or headless env)."""
    _resolve_unlocked_state(env)


# ---------------------------------------------------------------------------
# Public Bitwarden client operations
# ---------------------------------------------------------------------------


def status(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Return local Bitwarden authentication and unlock status without requiring network I/O."""
    env_map = dict(env if env is not None else os.environ)
    stored, backend = load_state(env_map)

    if _stored_unlocked_matches_server(stored, env_map):
        assert stored is not None
        return {
            "serverUrl": stored.server_url,
            "userEmail": stored.email,
            "status": "unlocked",
            "storage": backend,
            "authMethod": stored.auth_method,
        }

    if _has_headless_env(env_map):
        return {
            "serverUrl": resolve_server_url(env_map, stored),
            "userEmail": None,
            "status": "unlocked",
            "storage": "env",
            "authMethod": "apikey",
        }

    if stored is not None and stored.is_authenticated:
        has_session_override = False
        session_tok = env_map.get("BW_SESSION") or read_session()
        if session_tok:
            try:
                SymmetricKey.from_b64(session_tok)
                has_session_override = True
            except BitwardenCryptoError:
                has_session_override = False
        unlocked = stored.is_unlocked or has_session_override
        return {
            "serverUrl": stored.server_url,
            "userEmail": stored.email,
            "status": "unlocked" if unlocked else "locked",
            "storage": backend,
            "authMethod": stored.auth_method,
        }

    return {
        "serverUrl": stored.server_url if stored else resolve_server_url(env_map),
        "userEmail": None,
        "status": "unauthenticated",
        "storage": backend,
        "authMethod": None,
    }


def sync(env: dict[str, str] | None = None) -> None:
    """Sync the Bitwarden vault via `GET /api/sync`."""
    env_map = dict(env if env is not None else os.environ)
    try:
        state, persist = _resolve_unlocked_state(env_map)
        _sync_raw(state, persist=persist, env=env_map)
    except BitwardenError as exc:
        raise BitwardenError(f"failed to sync Bitwarden vault: {exc}") from exc


def _matches_search(item: dict[str, Any], needle: str) -> bool:
    low = needle.lower()
    for candidate in (item.get("name"), item.get("notes")):
        if isinstance(candidate, str) and low in candidate.lower():
            return True
    login = item.get("login")
    if isinstance(login, dict):
        username = login.get("username")
        if isinstance(username, str) and low in username.lower():
            return True
        for uri_entry in login.get("uris") or []:
            if isinstance(uri_entry, dict):
                uri_val = uri_entry.get("uri")
                if isinstance(uri_val, str) and low in uri_val.lower():
                    return True
    for field in item.get("fields") or []:
        if isinstance(field, dict):
            for part in (field.get("name"), field.get("value")):
                if isinstance(part, str) and low in part.lower():
                    return True
    return False


def list_items(*, env: dict[str, str] | None = None, search: str | None = None) -> list[dict[str, Any]]:
    """Fetch and decrypt all non-deleted items from `GET /api/sync`, optionally filtered by `search`."""
    env_map = dict(env if env is not None else os.environ)
    state, persist = _resolve_unlocked_state(env_map)
    payload = _sync_raw(state, persist=persist, env=env_map)
    user_key, org_keys = _extract_keys(state)
    raw_ciphers = get_ci(payload, "ciphers", "Ciphers") or []
    if not isinstance(raw_ciphers, list):
        raise BitwardenError("Bitwarden sync response has invalid ciphers list.")

    items: list[dict[str, Any]] = []
    for raw_cipher in raw_ciphers:
        if not isinstance(raw_cipher, dict):
            continue
        if get_ci(raw_cipher, "deletedDate", "DeletedDate"):
            continue
        try:
            decrypted = decrypt_cipher(raw_cipher, user_key, org_keys)
        except BitwardenCryptoError:
            # Skip ciphers belonging to organizations we do not have keys for when listing.
            if get_ci(raw_cipher, "organizationId", "OrganizationId"):
                continue
            raise BitwardenError("Failed to decrypt Bitwarden vault item.") from None
        if search is None or _matches_search(decrypted, search):
            items.append(decrypted)
    return items


def get_item(item_id: str, key: str, *, env: dict[str, str] | None = None) -> dict[str, Any]:
    """Fetch and decrypt a single cipher via `GET /api/ciphers/{id}`."""
    env_map = dict(env if env is not None else os.environ)
    state, persist = _resolve_unlocked_state(env_map)
    encoded_id = urllib.parse.quote(item_id, safe="")
    try:
        raw_cipher = _api_request(state, "GET", f"/ciphers/{encoded_id}", persist=persist, env=env_map)
    except BitwardenTimeout as exc:
        raise BitwardenTimeout(
            f"timed out resolving {key} from Bitwarden after {BW_TIMEOUT_SECONDS}s (item {item_id})"
        ) from exc
    except BitwardenError as exc:
        raise BitwardenError(f"failed to resolve {key} from Bitwarden: {exc}") from exc

    if not isinstance(raw_cipher, dict):
        raise BitwardenError(f"Bitwarden returned invalid JSON for {key}.")

    user_key, org_keys = _extract_keys(state)
    org_id = get_ci(raw_cipher, "organizationId", "OrganizationId")
    if org_id and str(org_id) not in org_keys:
        # Refresh profile once in case the user recently gained access to this organization.
        profile = _api_request(state, "GET", "/accounts/profile", persist=persist, env=env_map)
        if isinstance(profile, dict) and _apply_profile(state, profile) and persist:
            save_state(state, env=env_map)
        user_key, org_keys = _extract_keys(state)

    try:
        return decrypt_cipher(raw_cipher, user_key, org_keys)
    except BitwardenCryptoError as exc:
        raise BitwardenError(f"failed to decrypt {key} from Bitwarden: {exc}") from None


def fetch_items(item_ids: set[str], *, env: dict[str, str] | None = None) -> dict[str, dict[str, Any]]:
    """Fetch the requested item IDs with a single `GET /api/sync` + local decryption."""
    if not item_ids:
        return {}
    env_map = dict(env if env is not None else os.environ)
    state, persist = _resolve_unlocked_state(env_map)
    payload = _sync_raw(state, persist=persist, env=env_map)
    user_key, org_keys = _extract_keys(state)
    raw_ciphers = get_ci(payload, "ciphers", "Ciphers") or []
    if not isinstance(raw_ciphers, list):
        raise BitwardenError("Bitwarden sync response has invalid ciphers list.")

    found: dict[str, dict[str, Any]] = {}
    for raw_cipher in raw_ciphers:
        if not isinstance(raw_cipher, dict):
            continue
        if get_ci(raw_cipher, "deletedDate", "DeletedDate"):
            continue
        cid = get_ci(raw_cipher, "id", "Id")
        if cid is None or str(cid) not in item_ids:
            continue
        try:
            decrypted = decrypt_cipher(raw_cipher, user_key, org_keys)
        except BitwardenCryptoError as exc:
            raise BitwardenError(f"Failed to decrypt Bitwarden item {cid}: {exc}") from None
        found[str(cid)] = decrypted
    return found


def encode(value: str, *, env: dict[str, str] | None = None) -> str:
    """Base64-encode a JSON item string (native equivalent of `bw encode`, no subprocess)."""
    del env
    return base64.b64encode(value.encode("utf-8")).decode("ascii")


def _parse_item_payload(item_or_encoded: dict[str, Any] | str) -> dict[str, Any]:
    if isinstance(item_or_encoded, dict):
        return item_or_encoded
    text = item_or_encoded.strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    try:
        decoded = base64.b64decode(text, validate=True).decode("utf-8")
        parsed = json.loads(decoded)
        if isinstance(parsed, dict):
            return parsed
    except Exception as exc:
        raise BitwardenError("Invalid item payload passed to save_item.") from exc
    raise BitwardenError("Invalid item payload passed to save_item.")


def save_item(
    item_id: str | None,
    item_or_encoded: dict[str, Any] | str,
    *,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Encrypt and create (`POST /api/ciphers`) or update (`PUT /api/ciphers/{id}`) an item."""
    env_map = dict(env if env is not None else os.environ)
    item = _parse_item_payload(item_or_encoded)
    state, persist = _resolve_unlocked_state(env_map)
    user_key, org_keys = _extract_keys(state)
    try:
        encrypted = encrypt_cipher(item, user_key, org_keys)
    except BitwardenCryptoError as exc:
        raise BitwardenError(f"Failed to encrypt Bitwarden item: {exc}") from None

    if item_id:
        encoded_id = urllib.parse.quote(item_id, safe="")
        raw_response = _api_request(
            state,
            "PUT",
            f"/ciphers/{encoded_id}",
            json_body=encrypted,
            persist=persist,
            env=env_map,
        )
    elif item.get("organizationId") and item.get("collectionIds"):
        raw_response = _api_request(
            state,
            "POST",
            "/ciphers/create",
            json_body={"cipher": encrypted, "collectionIds": list(item["collectionIds"])},
            persist=persist,
            env=env_map,
        )
    else:
        raw_response = _api_request(
            state,
            "POST",
            "/ciphers",
            json_body=encrypted,
            persist=persist,
            env=env_map,
        )

    if not isinstance(raw_response, dict):
        raise BitwardenError("Bitwarden returned invalid JSON when saving the item.")
    try:
        return decrypt_cipher(raw_response, user_key, org_keys)
    except BitwardenCryptoError as exc:
        raise BitwardenError(f"Failed to decrypt saved Bitwarden item: {exc}") from None


# ---------------------------------------------------------------------------
# Auth & lifecycle operations
# ---------------------------------------------------------------------------


def config_server(url: str, *, env: dict[str, str] | None = None) -> int:
    """Validate and persist the Bitwarden/Vaultwarden server URL."""
    cleaned = url.strip().rstrip("/")
    resolve_endpoints(cleaned)  # Validates scheme/host.
    env_map = dict(env if env is not None else os.environ)
    state, _ = load_state(env_map)
    if state is None or state.server_url.rstrip("/") != cleaned:
        state = BitwardenState(server_url=cleaned)
    else:
        state.server_url = cleaned
    save_state(state, env=env_map)
    return 0


def login_apikey(env: dict[str, str], *, server: str | None = None) -> int:
    """Authenticate via API key (`grant_type=client_credentials`) and persist credentials.

    If `BW_PASSWORD` is present in `env`, also unlocks and persists vault keys immediately.
    """
    client_id = (env.get("BW_CLIENTID") or "").strip()
    client_secret = (env.get("BW_CLIENTSECRET") or "").strip()
    if not client_id or not client_secret:
        raise BitwardenError("API key login requires BW_CLIENTID and BW_CLIENTSECRET.")

    existing, _ = load_state(env)
    server_url = (server or "").strip().rstrip("/") or resolve_server_url(env, existing)
    if not server_url:
        raise BitwardenError("No Bitwarden/Vaultwarden server URL is configured.")
    resolve_endpoints(server_url)

    state = (
        existing
        if existing is not None and existing.server_url.rstrip("/") == server_url
        else BitwardenState(server_url=server_url)
    )
    state.server_url = server_url
    state.auth_method = "apikey"
    state.client_id = client_id
    state.client_secret = client_secret
    state.refresh_token = None
    state.clear_unlocked()

    token_resp = _token_client_credentials(server_url, client_id, client_secret, state.device_identifier)
    _apply_token_response(state, token_resp)
    assert state.access_token is not None
    profile = _fetch_profile(server_url, state.access_token)
    _apply_profile(state, profile)
    _ensure_kdf_metadata(state)

    if env.get("BW_PASSWORD"):
        _unlock_state_with_password(state, env["BW_PASSWORD"])

    save_state(state, env=env)
    _EPHEMERAL_CACHE.clear()
    return 0


def _prompt_two_factor(providers: dict[str, Any]) -> tuple[int, str]:
    available = [str(k) for k in providers]
    if not available:
        raise BitwardenError("Server requested two-factor authentication, but no providers were listed.")
    preferred_order = ("0", "1", "3", "2")
    default_provider = next((p for p in preferred_order if p in available), available[0])

    if len(available) == 1:
        chosen = available[0]
    else:
        print("Two-factor authentication providers:")
        for pid in available:
            label = _TWO_FACTOR_PROVIDER_NAMES.get(pid, f"Provider {pid}")
            print(f"  {pid}) {label}")
        raw_choice = input(f"Two-factor provider [{default_provider}]: ").strip()
        chosen = raw_choice if raw_choice in available else default_provider

    label = _TWO_FACTOR_PROVIDER_NAMES.get(chosen, f"Provider {chosen}")
    code = getpass.getpass(f"Two-factor code ({label}): ").strip()
    if not code:
        raise BitwardenError("Two-factor authentication code is required.")
    return int(chosen), code


def login_password(
    *,
    server: str | None = None,
    email: str | None = None,
    password: str | None = None,
    two_factor_callback: Callable[[dict[str, Any]], tuple[int, str]] | None = None,
    env: dict[str, str] | None = None,
) -> int:
    """Authenticate via email/password (`grant_type=password`), unlock, and persist keys."""
    env_map = dict(env if env is not None else os.environ)
    existing, _ = load_state(env_map)
    server_url = (server or "").strip().rstrip("/") or resolve_server_url(env_map, existing)
    if not server_url:
        raise BitwardenError("No Bitwarden/Vaultwarden server URL is configured.")
    resolve_endpoints(server_url)

    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    resolved_email = (email or env_map.get("BW_EMAIL") or "").strip()
    if not resolved_email:
        if not interactive:
            raise BitwardenError(
                "Email/password login requires an interactive terminal or BW_EMAIL/BW_PASSWORD; "
                "for headless environments prefer --method apikey."
            )
        resolved_email = input("Bitwarden email: ").strip()
    if not resolved_email:
        raise BitwardenError("Bitwarden email is required.")

    resolved_password = password if password is not None else env_map.get("BW_PASSWORD")
    if resolved_password is None:
        if not interactive:
            raise BitwardenError("Bitwarden master password is required.")
        resolved_password = getpass.getpass("Bitwarden master password: ")
    if not resolved_password:
        raise BitwardenError("Bitwarden master password cannot be empty.")

    state = (
        existing
        if existing is not None and existing.server_url.rstrip("/") == server_url
        else BitwardenState(server_url=server_url)
    )
    state.server_url = server_url
    state.email = resolved_email
    state.auth_method = "password"
    state.client_id = None
    state.client_secret = None
    state.clear_unlocked()

    kdf_cfg = prelogin(server_url, resolved_email)
    state.kdf = kdf_cfg.kdf
    state.kdf_iterations = kdf_cfg.iterations
    state.kdf_memory = kdf_cfg.memory
    state.kdf_parallelism = kdf_cfg.parallelism

    try:
        master_key = derive_master_key(resolved_password, resolved_email, kdf_cfg)
        password_hash = derive_master_password_hash(master_key, resolved_password)
    except BitwardenCryptoError as exc:
        raise BitwardenError(str(exc)) from None

    status_code, payload = _token_password(server_url, resolved_email, password_hash, state.device_identifier)
    if status_code == 400 and isinstance(payload, dict) and payload.get("TwoFactorProviders2"):
        providers = payload["TwoFactorProviders2"]
        if not isinstance(providers, dict):
            raise BitwardenError("Two-factor authentication is required.")
        if two_factor_callback is not None:
            tf_provider, tf_token = two_factor_callback(providers)
        elif interactive:
            tf_provider, tf_token = _prompt_two_factor(providers)
        else:
            raise BitwardenError(
                "Two-factor authentication is required. Run interactively or use API key login (--method apikey)."
            )
        status_code, payload = _token_password(
            server_url,
            resolved_email,
            password_hash,
            state.device_identifier,
            two_factor_provider=tf_provider,
            two_factor_token=tf_token,
            two_factor_remember=True,
        )

    if status_code < 200 or status_code >= 300 or not isinstance(payload, dict) or not payload.get("access_token"):
        raise BitwardenError(_extract_error_message(status_code, payload))

    _apply_token_response(state, payload)
    assert state.access_token is not None
    profile = _fetch_profile(server_url, state.access_token)
    _apply_profile(state, profile)
    _unlock_state_with_master_key(state, master_key)

    save_state(state, env=env_map)
    _EPHEMERAL_CACHE.clear()
    return 0


def unlock_raw(
    password: str | None = None,
    *,
    persist: bool = False,
    env: dict[str, str] | None = None,
) -> str:
    """Unlock the vault from master password and return the base64 64-byte symmetric key."""
    env_map = dict(env if env is not None else os.environ)
    state, _ = load_state(env_map)
    if state is None or not state.is_authenticated:
        raise BitwardenError("Bitwarden is not logged in. Run `oooconf secrets login` first.")

    resolved_password = password if password is not None else env_map.get("BW_PASSWORD")
    if resolved_password is None:
        if sys.stdin.isatty():
            resolved_password = getpass.getpass("Bitwarden master password: ")
        else:
            raise BitwardenError("Master password is required to unlock the vault.")
    if not resolved_password:
        raise BitwardenError("Master password cannot be empty.")

    if not state.enc_key or not state.email:
        profile = _api_request(state, "GET", "/accounts/profile", persist=persist, env=env_map)
        if isinstance(profile, dict):
            _apply_profile(state, profile)

    user_key = _unlock_state_with_password(state, resolved_password)
    if persist:
        save_state(state, env=env_map)
    return user_key.to_b64()


def lock(*, env: dict[str, str] | None = None) -> int:
    """Wipe unlocked keys and cached access token while retaining login configuration."""
    env_map = dict(env if env is not None else os.environ)
    _EPHEMERAL_CACHE.clear()
    state, _ = load_state(env_map)
    if state is not None:
        state.clear_unlocked()
        save_state(state, env=env_map)
    return 0


def logout(*, env: dict[str, str] | None = None) -> int:
    """Wipe all stored credentials, unlocked keys, state file, and legacy session file."""
    env_map = dict(env if env is not None else os.environ)
    _EPHEMERAL_CACHE.clear()
    clear_state(env=env_map)
    clear_session()
    return 0


# ---------------------------------------------------------------------------
# Reference parsing & field selection (unchanged public seam)
# ---------------------------------------------------------------------------


def parse_reference(reference: str) -> tuple[str, str]:
    if not reference.startswith(REFERENCE_PREFIX):
        raise ValueError(
            f"unsupported Bitwarden reference: {reference}. "
            "Use bw://item/<item-id>/(password|username|notes|uri|field/<field-name>)."
        )

    remainder = reference[len(REFERENCE_PREFIX) :]
    parts = [part for part in remainder.split("/") if part]
    if len(parts) < 2:
        raise ValueError(f"invalid Bitwarden reference: {reference}. Expected bw://item/<item-id>/<selector>.")

    item_id = parts[0]
    if parts[1] == "field":
        if len(parts) < 3:
            raise ValueError(
                f"invalid Bitwarden field reference: {reference}. Expected bw://item/<item-id>/field/<field-name>."
            )
        selector = "field/" + "/".join(parts[2:])
    else:
        selector = parts[1]

    return item_id, selector


def select_value(item: dict[str, Any], selector: str, key: str) -> str:
    if selector == "password":
        value = (item.get("login") or {}).get("password")
    elif selector == "username":
        value = (item.get("login") or {}).get("username")
    elif selector == "notes":
        value = item.get("notes")
    elif selector == "uri":
        uris = ((item.get("login") or {}).get("uris")) or []
        value = uris[0].get("uri") if uris else None
    elif selector.startswith("field/"):
        field_name = selector.split("/", 1)[1]
        value = None
        for field in item.get("fields") or []:
            if field.get("name") == field_name:
                value = field.get("value")
                break
    else:
        raise ValueError(
            f"unsupported Bitwarden selector for {key}: {selector}. "
            "Use password, username, notes, uri, or field/<field-name>."
        )

    if value is None:
        raise BitwardenError(f"Bitwarden item does not contain `{selector}` for {key}.")
    return str(value)


def resolve_reference(reference: str, key: str, cache: dict[str, dict[str, Any]] | None = None) -> str:
    item_id, selector = parse_reference(reference)
    item = cache[item_id] if cache is not None and item_id in cache else get_item(item_id, key)
    return select_value(item, selector, key)
