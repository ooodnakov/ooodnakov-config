"""Persistent credential & unlocked-key storage for the native Bitwarden client.

Primary backend: OS keyring (`keyring`, service `ooodnakov-config.bitwarden`).
Large payloads (such as RSA private keys + JWT tokens) are transparently chunked
across keyring entries so Windows Credential Manager's 2560-byte UTF-16LE limit is
never exceeded.

Fallback backend: private `0600` atomic JSON file at
`~/.config/ooodnakov/local/bw-state.json` when the OS keyring is unavailable
(`NoKeyringError` / `KeyringError`) or disabled via `OOODNAKOV_KEYRING=off`.
"""

from __future__ import annotations

import contextlib
import json
import os
import uuid
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import keyring
from keyring.errors import KeyringError, PasswordDeleteError
from private_files import ensure_private_directory, write_private_atomic

KEYRING_SERVICE = "ooodnakov-config.bitwarden"
KEYRING_ACCOUNT = "state"
KEYRING_CHUNK_SIZE = 900  # Safe under Windows Credential Manager's 2560-byte UTF-16LE limit (1280 chars).
STATE_RELATIVE_PATH = Path(".config/ooodnakov/local/bw-state.json")
_DISABLE_KEYRING_VALUES = frozenset({"0", "off", "false", "no", "disabled"})


@dataclass
class BitwardenState:
    """Persisted Bitwarden account metadata, auth credentials, and unlocked keys."""

    server_url: str = ""
    email: str | None = None
    auth_method: str | None = None  # "apikey" | "password"
    client_id: str | None = None
    client_secret: str | None = None
    refresh_token: str | None = None
    device_identifier: str = field(default_factory=lambda: str(uuid.uuid4()))
    access_token: str | None = None
    expires_at: float | None = None
    kdf: int | None = None
    kdf_iterations: int | None = None
    kdf_memory: int | None = None
    kdf_parallelism: int | None = None
    enc_key: str | None = None
    enc_private_key: str | None = None
    enc_org_keys: dict[str, str] = field(default_factory=dict)
    symmetric_key: str | None = None
    private_key: str | None = None
    org_keys: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BitwardenState:
        enc_org = data.get("enc_org_keys")
        org = data.get("org_keys")
        return cls(
            server_url=str(data.get("server_url") or ""),
            email=data.get("email"),
            auth_method=data.get("auth_method"),
            client_id=data.get("client_id"),
            client_secret=data.get("client_secret"),
            refresh_token=data.get("refresh_token"),
            device_identifier=str(data.get("device_identifier") or uuid.uuid4()),
            access_token=data.get("access_token"),
            expires_at=float(data["expires_at"]) if data.get("expires_at") is not None else None,
            kdf=int(data["kdf"]) if data.get("kdf") is not None else None,
            kdf_iterations=int(data["kdf_iterations"]) if data.get("kdf_iterations") is not None else None,
            kdf_memory=int(data["kdf_memory"]) if data.get("kdf_memory") is not None else None,
            kdf_parallelism=int(data["kdf_parallelism"]) if data.get("kdf_parallelism") is not None else None,
            enc_key=data.get("enc_key"),
            enc_private_key=data.get("enc_private_key"),
            enc_org_keys=dict(enc_org) if isinstance(enc_org, dict) else {},
            symmetric_key=data.get("symmetric_key"),
            private_key=data.get("private_key"),
            org_keys=dict(org) if isinstance(org, dict) else {},
        )

    @property
    def is_authenticated(self) -> bool:
        return bool(
            self.server_url and (self.access_token or self.refresh_token or (self.client_id and self.client_secret))
        )

    @property
    def is_unlocked(self) -> bool:
        return bool(self.is_authenticated and self.symmetric_key)

    def clear_unlocked(self) -> None:
        """Wipe decrypted keys and cached access token while retaining login config."""
        self.symmetric_key = None
        self.private_key = None
        self.org_keys = {}
        self.access_token = None
        self.expires_at = None


def state_file_path() -> Path:
    return Path.home() / STATE_RELATIVE_PATH


def keyring_disabled(env: Mapping[str, str] | None = None) -> bool:
    raw = (
        env.get("OOODNAKOV_KEYRING")
        if env is not None and "OOODNAKOV_KEYRING" in env
        else os.environ.get("OOODNAKOV_KEYRING", "")
    )
    return (raw or "").strip().lower() in _DISABLE_KEYRING_VALUES


def _keyring_delete_quiet(account: str) -> None:
    with contextlib.suppress(PasswordDeleteError, KeyringError, RuntimeError, OSError):
        keyring.delete_password(KEYRING_SERVICE, account)


def _keyring_read_raw() -> str | None:
    raw = keyring.get_password(KEYRING_SERVICE, KEYRING_ACCOUNT)
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if isinstance(parsed, dict) and isinstance(parsed.get("__chunks__"), int):
        count = parsed["__chunks__"]
        pieces: list[str] = []
        for idx in range(count):
            part = keyring.get_password(KEYRING_SERVICE, f"{KEYRING_ACCOUNT}:{idx}")
            if part is None:
                return None
            pieces.append(part)
        return "".join(pieces)
    return raw


def _keyring_write_raw(payload: str) -> None:
    old_chunks = 0
    try:
        prev = keyring.get_password(KEYRING_SERVICE, KEYRING_ACCOUNT)
        if prev:
            prev_obj = json.loads(prev)
            if isinstance(prev_obj, dict) and isinstance(prev_obj.get("__chunks__"), int):
                old_chunks = prev_obj["__chunks__"]
    except (KeyringError, json.JSONDecodeError, RuntimeError, OSError):
        old_chunks = 0

    if len(payload) <= KEYRING_CHUNK_SIZE:
        keyring.set_password(KEYRING_SERVICE, KEYRING_ACCOUNT, payload)
        new_chunks = 0
    else:
        chunks = [payload[i : i + KEYRING_CHUNK_SIZE] for i in range(0, len(payload), KEYRING_CHUNK_SIZE)]
        for idx, chunk in enumerate(chunks):
            keyring.set_password(KEYRING_SERVICE, f"{KEYRING_ACCOUNT}:{idx}", chunk)
        manifest = json.dumps({"__chunks__": len(chunks)}, separators=(",", ":"))
        keyring.set_password(KEYRING_SERVICE, KEYRING_ACCOUNT, manifest)
        new_chunks = len(chunks)

    for stale_idx in range(new_chunks, old_chunks):
        _keyring_delete_quiet(f"{KEYRING_ACCOUNT}:{stale_idx}")


def _keyring_clear() -> None:
    old_chunks = 0
    try:
        prev = keyring.get_password(KEYRING_SERVICE, KEYRING_ACCOUNT)
        if prev:
            prev_obj = json.loads(prev)
            if isinstance(prev_obj, dict) and isinstance(prev_obj.get("__chunks__"), int):
                old_chunks = prev_obj["__chunks__"]
    except (KeyringError, json.JSONDecodeError, RuntimeError, OSError):
        old_chunks = 0

    _keyring_delete_quiet(KEYRING_ACCOUNT)
    for idx in range(old_chunks):
        _keyring_delete_quiet(f"{KEYRING_ACCOUNT}:{idx}")


def _read_state_file() -> BitwardenState | None:
    path = state_file_path()
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return BitwardenState.from_dict(data)


def _write_state_file(state: BitwardenState) -> Path:
    path = state_file_path()
    ensure_private_directory(path.parent)
    payload = json.dumps(state.to_dict(), indent=2, sort_keys=True) + "\n"
    write_private_atomic(path, payload)
    return path


def _delete_state_file() -> None:
    path = state_file_path()
    if path.exists():
        path.unlink()


def load_state(env: dict[str, str] | None = None) -> tuple[BitwardenState | None, str]:
    """Load persisted Bitwarden state and return `(state, backend_name)`.

    `backend_name` is `"keyring"`, `"file"`, or `"none"`.
    """
    if not keyring_disabled(env):
        try:
            raw = _keyring_read_raw()
            if raw is not None:
                data = json.loads(raw)
                if isinstance(data, dict):
                    return BitwardenState.from_dict(data), "keyring"
            # Keyring is reachable but empty; check fallback file if present.
            file_state = _read_state_file()
            if file_state is not None:
                return file_state, "file"
            return None, "keyring"
        except (KeyringError, json.JSONDecodeError, RuntimeError, OSError):
            pass

    file_state = _read_state_file()
    if file_state is not None:
        return file_state, "file"
    return None, "file"


def save_state(state: BitwardenState, env: dict[str, str] | None = None) -> str:
    """Persist Bitwarden state to OS keyring or atomic `0600` fallback file.

    Returns the backend used: `"keyring"` or `"file"`.
    """
    payload = json.dumps(state.to_dict(), separators=(",", ":"), sort_keys=True)
    if not keyring_disabled(env):
        try:
            _keyring_write_raw(payload)
            # Remove any stale plaintext fallback file once keyring storage succeeds.
            _delete_state_file()
            return "keyring"
        except (KeyringError, RuntimeError, OSError):
            pass

    _write_state_file(state)
    return "file"


def clear_state(env: dict[str, str] | None = None) -> None:
    """Wipe persisted Bitwarden state from both OS keyring and fallback file."""
    if not keyring_disabled(env):
        _keyring_clear()
    _delete_state_file()
