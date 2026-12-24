"""Comprehensive unit tests for the native Python Bitwarden / Vaultwarden client.

Covers:
- Exact Bitwarden cryptography (PBKDF2, Argon2id, HKDF-Expand-only stretching,
  master password hash, EncString types 0/2/3/4, RSA-OAEP org keys, per-cipher keys)
- Endpoint routing (self-hosted Vaultwarden + official Bitwarden .com / .eu)
- OS keyring persistence (including large-payload chunking) & atomic 0600 file fallback
- Full mocked-HTTP client flows with real end-to-end encryption (API key, password + 2FA,
  transparent token refresh & 401 retry, headless fleet zero-touch env flow, lock/logout,
  org items, native encrypted create/update, timeout & secret-redaction checks).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import os
import sys
import time
import urllib.error
import urllib.parse
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import hashes, padding, serialization
from cryptography.hazmat.primitives.asymmetric import padding as asym_padding
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from keyring.errors import KeyringError, NoKeyringError

SCRIPTS_CLI_DIR = Path(__file__).resolve().parents[1] / "scripts" / "cli"
if str(SCRIPTS_CLI_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_CLI_DIR))

import bitwarden_cli as bw_cli  # noqa: E402
import bitwarden_crypto as bw_crypto  # noqa: E402
import bitwarden_store as bw_store  # noqa: E402

# ---------------------------------------------------------------------------
# Helpers: fake keyring & fake Vaultwarden HTTP server with real crypto
# ---------------------------------------------------------------------------


class _FakeKeyring:
    def __init__(self, *, fail_with: Exception | None = None) -> None:
        self.data: dict[tuple[str, str], str] = {}
        self.fail_with = fail_with

    def get_password(self, service: str, account: str) -> str | None:
        if self.fail_with is not None:
            raise self.fail_with
        return self.data.get((service, account))

    def set_password(self, service: str, account: str, value: str) -> None:
        if self.fail_with is not None:
            raise self.fail_with
        self.data[(service, account)] = value

    def delete_password(self, service: str, account: str) -> None:
        if self.fail_with is not None:
            raise self.fail_with
        self.data.pop((service, account), None)


class _FakeHttpResponse:
    def __init__(self, status: int, body: dict[str, Any] | str) -> None:
        self.status = status
        self._raw = (json.dumps(body) if isinstance(body, dict) else body).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class _FakeVaultwardenServer:
    """In-memory Vaultwarden server speaking real Bitwarden crypto & REST protocol."""

    def __init__(
        self,
        *,
        server_url: str = "https://vault.example.test",
        email: str = "Alice@Example.com",
        password: str = "Correct-Horse-Battery-Staple!",
        kdf_config: bw_crypto.KdfConfig | None = None,
        client_id: str = "user.test-client-id",
        client_secret: str = "test-client-secret-xyz",
        require_2fa: bool = False,
        valid_2fa_code: str = "654321",
        with_org: bool = True,
    ) -> None:
        self.server_url = server_url.rstrip("/")
        self.email = email
        self.password = password
        self.kdf_config = kdf_config or bw_crypto.KdfConfig(kdf=bw_crypto.KDF_PBKDF2, iterations=1000)
        self.client_id = client_id
        self.client_secret = client_secret
        self.require_2fa = require_2fa
        self.valid_2fa_code = valid_2fa_code

        # Real Bitwarden key hierarchy
        self.master_key = bw_crypto.derive_master_key(password, email, self.kdf_config)
        self.password_hash = bw_crypto.derive_master_password_hash(self.master_key, password)
        self.stretched_key = bw_crypto.stretch_master_key(self.master_key)
        self.user_key = bw_crypto.SymmetricKey(enc_key=os.urandom(32), mac_key=os.urandom(32))
        self.enc_user_key = bw_crypto.encrypt_bytes(self.user_key.to_bytes(), self.stretched_key)

        self.rsa_private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.private_key_der = self.rsa_private.private_bytes(
            encoding=serialization.Encoding.DER,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        self.enc_private_key = bw_crypto.encrypt_bytes(self.private_key_der, self.user_key)

        self.organizations: list[dict[str, Any]] = []
        self.org_keys: dict[str, bw_crypto.SymmetricKey] = {}
        if with_org:
            self.org_id = "org-1111-2222"
            org_sym = bw_crypto.SymmetricKey(enc_key=os.urandom(32), mac_key=os.urandom(32))
            self.org_keys[self.org_id] = org_sym
            ct = self.rsa_private.public_key().encrypt(
                org_sym.to_bytes(),
                asym_padding.OAEP(
                    mgf=asym_padding.MGF1(algorithm=hashes.SHA1()),
                    algorithm=hashes.SHA1(),
                    label=None,
                ),
            )
            enc_org_key = f"4.{base64.b64encode(ct).decode('ascii')}"
            self.organizations.append({"id": self.org_id, "name": "Ops Team", "key": enc_org_key})

        self.valid_tokens: set[str] = set()
        self.refresh_tokens: set[str] = set()
        self.token_counter = 0
        self.ciphers: dict[str, dict[str, Any]] = {}
        self.requests: list[tuple[str, str, Any]] = []
        self.force_401_once = False

    def add_plaintext_cipher(self, item_id: str, item: dict[str, Any]) -> None:
        encrypted = bw_crypto.encrypt_cipher(item, self.user_key, self.org_keys)
        encrypted["id"] = item_id
        if item.get("deletedDate"):
            encrypted["deletedDate"] = item["deletedDate"]
        self.ciphers[item_id] = encrypted

    def _issue_token(self, *, with_refresh: bool) -> dict[str, Any]:
        self.token_counter += 1
        access_tok = f"access-tok-{self.token_counter}"
        self.valid_tokens.add(access_tok)
        body: dict[str, Any] = {
            "access_token": access_tok,
            "expires_in": 3600,
            "token_type": "Bearer",
            "Key": self.enc_user_key,
            "PrivateKey": self.enc_private_key,
            "Kdf": self.kdf_config.kdf,
            "KdfIterations": self.kdf_config.iterations,
            "KdfMemory": self.kdf_config.memory,
            "KdfParallelism": self.kdf_config.parallelism,
        }
        if with_refresh:
            refresh_tok = f"refresh-tok-{self.token_counter}"
            self.refresh_tokens.add(refresh_tok)
            body["refresh_token"] = refresh_tok
        return body

    def _profile(self) -> dict[str, Any]:
        return {
            "id": "user-uuid-1",
            "email": self.email,
            "key": self.enc_user_key,
            "privateKey": self.enc_private_key,
            "organizations": self.organizations,
        }

    def _http_error(self, url: str, code: int, body: dict[str, Any]) -> urllib.error.HTTPError:
        return urllib.error.HTTPError(
            url,
            code,
            "Error",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(json.dumps(body).encode("utf-8")),
        )

    def _check_auth(self, request: Any) -> None:
        auth = request.get_header("Authorization") or ""
        token = auth.removeprefix("Bearer ").strip()
        if self.force_401_once:
            self.force_401_once = False
            raise self._http_error(request.full_url, 401, {"message": "Token expired"})
        if not token or token not in self.valid_tokens:
            raise self._http_error(request.full_url, 401, {"message": "Unauthorized"})

    def urlopen(self, request: Any, timeout: float = 30, context: Any = None) -> _FakeHttpResponse:
        del timeout, context
        method = request.get_method()
        url = request.full_url
        parsed = urllib.parse.urlparse(url)
        path = parsed.path
        raw_body = request.data.decode("utf-8") if request.data else ""
        content_type = request.get_header("Content-type") or ""
        if "application/json" in content_type and raw_body:
            body_parsed: Any = json.loads(raw_body)
        elif "application/x-www-form-urlencoded" in content_type and raw_body:
            body_parsed = {k: v[0] for k, v in urllib.parse.parse_qs(raw_body).items()}
        else:
            body_parsed = raw_body
        self.requests.append((method, path, body_parsed))

        if path.endswith("/accounts/prelogin") and method == "POST":
            return _FakeHttpResponse(
                200,
                {
                    "kdf": self.kdf_config.kdf,
                    "kdfIterations": self.kdf_config.iterations,
                    "kdfMemory": self.kdf_config.memory,
                    "kdfParallelism": self.kdf_config.parallelism,
                },
            )

        if path.endswith("/connect/token") and method == "POST":
            grant = body_parsed.get("grant_type")
            if grant == "client_credentials":
                if (
                    body_parsed.get("client_id") != self.client_id
                    or body_parsed.get("client_secret") != self.client_secret
                ):
                    raise self._http_error(
                        url, 400, {"error": "invalid_client", "error_description": "Invalid API key"}
                    )
                return _FakeHttpResponse(200, self._issue_token(with_refresh=False))

            if grant == "password":
                if (
                    body_parsed.get("username") != self.email.strip().lower()
                    or body_parsed.get("password") != self.password_hash
                ):
                    raise self._http_error(
                        url,
                        400,
                        {"error": "invalid_grant", "error_description": "Username or password is incorrect."},
                    )
                if self.require_2fa:
                    tf_token = body_parsed.get("twoFactorToken")
                    if not tf_token:
                        raise self._http_error(
                            url,
                            400,
                            {
                                "error": "invalid_grant",
                                "error_description": "Two factor required.",
                                "TwoFactorProviders2": {"0": None, "1": {"Email": "a***@example.com"}},
                            },
                        )
                    if tf_token != self.valid_2fa_code:
                        raise self._http_error(
                            url,
                            400,
                            {"error": "invalid_grant", "error_description": "Two-step token is invalid."},
                        )
                return _FakeHttpResponse(200, self._issue_token(with_refresh=True))

            if grant == "refresh_token":
                rt = body_parsed.get("refresh_token")
                if rt not in self.refresh_tokens:
                    raise self._http_error(url, 400, {"error": "invalid_grant", "error_description": "Invalid refresh"})
                return _FakeHttpResponse(200, self._issue_token(with_refresh=True))

            raise self._http_error(url, 400, {"error": "unsupported_grant_type"})

        if path.endswith("/accounts/profile") and method == "GET":
            self._check_auth(request)
            return _FakeHttpResponse(200, self._profile())

        if path.endswith("/sync") and method == "GET":
            self._check_auth(request)
            return _FakeHttpResponse(200, {"profile": self._profile(), "ciphers": list(self.ciphers.values())})

        if path.endswith("/ciphers") and method == "POST":
            self._check_auth(request)
            new_id = f"cipher-{len(self.ciphers) + 1}"
            saved = dict(body_parsed)
            saved["id"] = new_id
            self.ciphers[new_id] = saved
            return _FakeHttpResponse(200, saved)

        if "/ciphers/" in path:
            self._check_auth(request)
            cid = urllib.parse.unquote(path.split("/ciphers/", 1)[1])
            if method == "GET":
                if cid not in self.ciphers:
                    raise self._http_error(url, 404, {"message": "Cipher not found"})
                return _FakeHttpResponse(200, self.ciphers[cid])
            if method == "PUT":
                if cid not in self.ciphers:
                    raise self._http_error(url, 404, {"message": "Cipher not found"})
                updated = dict(body_parsed)
                updated["id"] = cid
                self.ciphers[cid] = updated
                return _FakeHttpResponse(200, updated)

        raise self._http_error(url, 404, {"message": f"Unknown route {method} {path}"})


def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, keyring_off: bool = True) -> Path:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local/share"))
    monkeypatch.setattr(Path, "home", lambda: home)
    for var in ("BW_SESSION", "BW_CLIENTID", "BW_CLIENTSECRET", "BW_PASSWORD", "BW_EMAIL", "OOODNAKOV_BW_SERVER"):
        monkeypatch.delenv(var, raising=False)
    if keyring_off:
        monkeypatch.setenv("OOODNAKOV_KEYRING", "off")
    else:
        monkeypatch.delenv("OOODNAKOV_KEYRING", raising=False)
    bw_cli._EPHEMERAL_CACHE.clear()
    return home


# ---------------------------------------------------------------------------
# 1. Cryptography tests & known-answer vectors
# ---------------------------------------------------------------------------


def test_pbkdf2_master_key_hash_and_hkdf_expand_only_kat() -> None:
    email = "  User@Example.COM \n"
    password = "my-secret-password"
    cfg = bw_crypto.parse_kdf_config({"Kdf": 0, "KdfIterations": 100})
    assert cfg == bw_crypto.KdfConfig(kdf=0, iterations=100, memory=None, parallelism=None)

    # Known-answer reference for PBKDF2-HMAC-SHA256
    expected_master = hashlib.pbkdf2_hmac("sha256", b"my-secret-password", b"user@example.com", 100, dklen=32)
    master_key = bw_crypto.derive_master_key(password, email, cfg)
    assert master_key == expected_master

    # Known-answer reference for master password hash
    expected_hash = base64.b64encode(
        hashlib.pbkdf2_hmac("sha256", expected_master, b"my-secret-password", 1, dklen=32)
    ).decode("ascii")
    assert bw_crypto.derive_master_password_hash(master_key, password) == expected_hash

    # Mathematical KAT for HKDF-Expand ONLY (RFC 5869 Expand without Extract):
    # For L=32 (one SHA-256 block), HKDF-Expand(PRK, info, 32) == HMAC-SHA256(PRK, info || 0x01).
    expected_enc = hmac.new(master_key, b"enc\x01", hashlib.sha256).digest()
    expected_mac = hmac.new(master_key, b"mac\x01", hashlib.sha256).digest()
    stretched = bw_crypto.stretch_master_key(master_key)
    assert stretched.enc_key == expected_enc
    assert stretched.mac_key == expected_mac

    # Must NOT match HKDF-Extract + HKDF-Expand!
    wrong_hkdf_enc = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"enc").derive(master_key)
    assert stretched.enc_key != wrong_hkdf_enc


def test_argon2id_kdf_derivation_and_pascal_camel_parsing() -> None:
    cfg_camel = bw_crypto.parse_kdf_config({"kdf": 1, "kdfIterations": 2, "kdfMemory": 16, "kdfParallelism": 2})
    cfg_pascal = bw_crypto.parse_kdf_config({"Kdf": 1, "KdfIterations": 2, "KdfMemory": 16, "KdfParallelism": 2})
    assert cfg_camel == cfg_pascal

    key_a = bw_crypto.derive_master_key("p@ssw0rd", "Alice@Example.org", cfg_camel)
    key_b = bw_crypto.derive_master_key("p@ssw0rd", "  alice@example.org ", cfg_pascal)
    assert len(key_a) == 32
    assert key_a == key_b

    # Verify against raw argon2 with SHA-256(lowercase email) salt and memory_cost = kdfMemory * 1024 KiB
    from argon2.low_level import Type, hash_secret_raw

    expected = hash_secret_raw(
        secret=b"p@ssw0rd",
        salt=hashlib.sha256(b"alice@example.org").digest(),
        time_cost=2,
        memory_cost=16 * 1024,
        parallelism=2,
        hash_len=32,
        type=Type.ID,
    )
    assert key_a == expected


def test_encstring_type2_roundtrip_tamper_detection_and_type0_legacy() -> None:
    key = bw_crypto.SymmetricKey(enc_key=os.urandom(32), mac_key=os.urandom(32))

    # Random IV produces unique ciphertexts for identical plaintext
    enc1 = bw_crypto.encrypt_string("Пароль 🔑 naïve", key)
    enc2 = bw_crypto.encrypt_string("Пароль 🔑 naïve", key)
    assert enc1.startswith("2.")
    assert enc1 != enc2
    assert bw_crypto.decrypt_string(enc1, key) == "Пароль 🔑 naïve"
    assert bw_crypto.decrypt_string(enc2, key) == "Пароль 🔑 naïve"

    # Empty string and exact 16-byte block boundary
    assert bw_crypto.decrypt_string(bw_crypto.encrypt_string("", key), key) == ""
    assert bw_crypto.decrypt_string(bw_crypto.encrypt_string("0123456789abcdef", key), key) == "0123456789abcdef"

    # Tampering with IV, ciphertext, or MAC must fail MAC check
    _, parts = bw_crypto.parse_enc_string(enc1)
    for idx in (0, 1, 2):
        mutated = list(parts)
        raw = bytearray(base64.b64decode(mutated[idx]))
        raw[0] ^= 0x01
        mutated[idx] = base64.b64encode(bytes(raw)).decode("ascii")
        tampered = "2." + "|".join(mutated)
        with pytest.raises(bw_crypto.BitwardenCryptoError, match="MAC verification failed"):
            bw_crypto.decrypt_string(tampered, key)

    # Legacy Type 0 EncString read support (`0.<b64_iv>|<b64_ct>`)
    iv = os.urandom(16)
    padder = padding.PKCS7(128).padder()
    padded = padder.update(b"legacy-secret") + padder.finalize()
    ct = Cipher(algorithms.AES(key.enc_key), modes.CBC(iv)).encryptor()
    ct_bytes = ct.update(padded) + ct.finalize()
    type0 = f"0.{base64.b64encode(iv).decode('ascii')}|{base64.b64encode(ct_bytes).decode('ascii')}"
    assert bw_crypto.decrypt_string(type0, key) == "legacy-secret"


def test_rsa_org_key_and_per_cipher_key_decryption() -> None:
    user_key = bw_crypto.SymmetricKey(enc_key=os.urandom(32), mac_key=os.urandom(32))
    org_key = bw_crypto.SymmetricKey(enc_key=os.urandom(32), mac_key=os.urandom(32))
    cipher_key = bw_crypto.SymmetricKey(enc_key=os.urandom(32), mac_key=os.urandom(32))

    rsa_priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    priv_der = rsa_priv.private_bytes(
        serialization.Encoding.DER,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    enc_priv = bw_crypto.encrypt_bytes(priv_der, user_key)
    dec_priv = bw_crypto.decrypt_private_key(enc_priv, user_key)
    assert dec_priv == priv_der

    # Type 4 RSA-OAEP-SHA1
    ct_sha1 = rsa_priv.public_key().encrypt(
        org_key.to_bytes(),
        asym_padding.OAEP(mgf=asym_padding.MGF1(hashes.SHA1()), algorithm=hashes.SHA1(), label=None),
    )
    enc_org = f"4.{base64.b64encode(ct_sha1).decode('ascii')}"
    orgs = bw_crypto.decrypt_org_keys([{"id": "org-1", "key": enc_org}], dec_priv)
    assert orgs["org-1"] == org_key

    # Per-cipher key nested inside org cipher
    raw_cipher = {
        "id": "item-org-1",
        "organizationId": "org-1",
        "type": 1,
        "key": bw_crypto.encrypt_bytes(cipher_key.to_bytes(), org_key),
        "name": bw_crypto.encrypt_string("Shared Prod DB", cipher_key),
        "notes": bw_crypto.encrypt_string("org note", cipher_key),
        "login": {
            "username": bw_crypto.encrypt_string("dbadmin", cipher_key),
            "password": bw_crypto.encrypt_string("super-org-pass", cipher_key),
            "uris": [{"uri": bw_crypto.encrypt_string("https://db.internal", cipher_key), "match": None}],
        },
        "fields": [
            {
                "name": bw_crypto.encrypt_string("REGION", cipher_key),
                "value": bw_crypto.encrypt_string("eu-central-1", cipher_key),
                "type": 0,
            }
        ],
    }
    decrypted = bw_crypto.decrypt_cipher(raw_cipher, user_key, orgs)
    assert bw_cli.select_value(decrypted, "password", "DB_PASS") == "super-org-pass"
    assert bw_cli.select_value(decrypted, "username", "DB_USER") == "dbadmin"
    assert bw_cli.select_value(decrypted, "notes", "DB_NOTES") == "org note"
    assert bw_cli.select_value(decrypted, "uri", "DB_URI") == "https://db.internal"
    assert bw_cli.select_value(decrypted, "field/REGION", "DB_REGION") == "eu-central-1"


# ---------------------------------------------------------------------------
# 2. Endpoint routing tests
# ---------------------------------------------------------------------------


def test_endpoint_routing_cloud_and_self_hosted() -> None:
    assert bw_cli.resolve_endpoints("https://vault.bitwarden.com") == (
        "https://identity.bitwarden.com",
        "https://api.bitwarden.com",
    )
    assert bw_cli.resolve_endpoints("https://vault.bitwarden.eu/") == (
        "https://identity.bitwarden.eu",
        "https://api.bitwarden.eu",
    )
    assert bw_cli.resolve_endpoints("https://vault.my-homelab.example/") == (
        "https://vault.my-homelab.example/identity",
        "https://vault.my-homelab.example/api",
    )
    assert bw_cli.resolve_endpoints("http://127.0.0.1:8000/bw") == (
        "http://127.0.0.1:8000/bw/identity",
        "http://127.0.0.1:8000/bw/api",
    )
    with pytest.raises(bw_cli.BitwardenError, match="Invalid Bitwarden server URL"):
        bw_cli.resolve_endpoints("ftp://vault.example")


# ---------------------------------------------------------------------------
# 3. Keyring persistence, chunking, and 0600 file fallback tests
# ---------------------------------------------------------------------------


def test_keyring_storage_chunking_and_cleanup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = _isolate(monkeypatch, tmp_path, keyring_off=False)
    fake_kr = _FakeKeyring()
    monkeypatch.setattr(bw_store.keyring, "get_password", fake_kr.get_password)
    monkeypatch.setattr(bw_store.keyring, "set_password", fake_kr.set_password)
    monkeypatch.setattr(bw_store.keyring, "delete_password", fake_kr.delete_password)

    # Large state (>900 chars) exercises chunking for Windows Credential Manager safety.
    big_state = bw_store.BitwardenState(
        server_url="https://vault.example.test",
        email="alice@example.com",
        auth_method="apikey",
        client_id="user.cid",
        client_secret="csec",
        access_token="A" * 1200,
        private_key="B" * 1600,
        symmetric_key="C" * 88,
    )
    backend = bw_store.save_state(big_state)
    assert backend == "keyring"
    assert not (home / ".config/ooodnakov/local/bw-state.json").exists()
    assert any(acct.startswith("state:") for _, acct in fake_kr.data)

    loaded, load_backend = bw_store.load_state()
    assert load_backend == "keyring"
    assert loaded == big_state

    # Shrinking state cleans up old chunk accounts.
    small_state = bw_store.BitwardenState(server_url="https://vault.example.test")
    assert bw_store.save_state(small_state) == "keyring"
    assert list(fake_kr.data.keys()) == [(bw_store.KEYRING_SERVICE, bw_store.KEYRING_ACCOUNT)]

    bw_store.clear_state()
    assert fake_kr.data == {}


@pytest.mark.parametrize("err", [NoKeyringError("no backend"), KeyringError("locked keyring")])
def test_keyring_error_falls_back_to_private_atomic_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, err: Exception
) -> None:
    home = _isolate(monkeypatch, tmp_path, keyring_off=False)
    broken_kr = _FakeKeyring(fail_with=err)
    monkeypatch.setattr(bw_store.keyring, "get_password", broken_kr.get_password)
    monkeypatch.setattr(bw_store.keyring, "set_password", broken_kr.set_password)
    monkeypatch.setattr(bw_store.keyring, "delete_password", broken_kr.delete_password)

    state = bw_store.BitwardenState(
        server_url="https://vault.example.test",
        email="alice@example.com",
        symmetric_key="secret-sym-key",
    )
    assert bw_store.save_state(state) == "file"
    state_file = home / ".config/ooodnakov/local/bw-state.json"
    assert state_file.is_file()
    if os.name != "nt":
        assert (state_file.stat().st_mode & 0o777) == 0o600

    loaded, backend = bw_store.load_state()
    assert backend == "file"
    assert loaded == state


# ---------------------------------------------------------------------------
# 4. Full mocked-HTTP native client flows with real crypto
# ---------------------------------------------------------------------------


def test_apikey_login_unlock_zero_prompt_sync_org_save_lock_logout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = _isolate(monkeypatch, tmp_path, keyring_off=False)
    fake_kr = _FakeKeyring()
    monkeypatch.setattr(bw_store.keyring, "get_password", fake_kr.get_password)
    monkeypatch.setattr(bw_store.keyring, "set_password", fake_kr.set_password)
    monkeypatch.setattr(bw_store.keyring, "delete_password", fake_kr.delete_password)

    srv = _FakeVaultwardenServer()
    srv.add_plaintext_cipher(
        "item-personal",
        {
            "type": 1,
            "name": "GitHub",
            "notes": "personal token",
            "login": {
                "username": "octocat",
                "password": "ghp_real_secret_value",
                "uris": [{"uri": "https://github.com", "match": None}],
            },
            "fields": [{"name": "API_TOKEN", "value": "tok_999", "type": 1}],
        },
    )
    srv.add_plaintext_cipher(
        "item-org",
        {
            "type": 2,
            "organizationId": srv.org_id,
            "name": "Team Prod Key",
            "notes": "org-secret-42",
            "secureNote": {"type": 0},
        },
    )
    srv.add_plaintext_cipher(
        "item-deleted",
        {
            "type": 2,
            "name": "Deleted Note",
            "notes": "should not appear",
            "deletedDate": "2026-01-01T00:00:00Z",
        },
    )
    monkeypatch.setattr(bw_cli.urllib.request, "urlopen", srv.urlopen)

    # 1. Configure server + API key login (without BW_PASSWORD -> locked)
    assert bw_cli.config_server(srv.server_url) == 0
    assert (
        bw_cli.login_apikey(
            {"BW_CLIENTID": srv.client_id, "BW_CLIENTSECRET": srv.client_secret},
            server=srv.server_url,
        )
        == 0
    )
    assert bw_cli.status()["status"] == "locked"

    # 2. Unlock once and persist to OS keyring
    sym_b64 = bw_cli.unlock_raw(srv.password, persist=True)
    assert len(base64.b64decode(sym_b64)) == 64
    st = bw_cli.status()
    assert st["status"] == "unlocked"
    assert st["storage"] == "keyring"

    # 3. Zero-unlock subsequent operations (no password, no BW_SESSION!)
    fetched = bw_cli.fetch_items({"item-personal", "item-org", "item-deleted"})
    assert set(fetched.keys()) == {"item-personal", "item-org"}
    assert bw_cli.select_value(fetched["item-personal"], "password", "GH") == "ghp_real_secret_value"
    assert bw_cli.select_value(fetched["item-personal"], "field/API_TOKEN", "GH") == "tok_999"
    assert bw_cli.select_value(fetched["item-org"], "notes", "ORG") == "org-secret-42"

    # Single GET /ciphers/{id}
    single = bw_cli.get_item("item-org", "ORG_KEY")
    assert single["notes"] == "org-secret-42"

    # 4. Transparent 401 refresh + retry
    srv.force_401_once = True
    items = bw_cli.list_items(search="github")
    assert len(items) == 1
    assert items[0]["id"] == "item-personal"

    # 5. Native encrypted create (POST /ciphers) & update (PUT /ciphers/{id})
    created = bw_cli.save_item(
        None,
        {"type": 2, "name": "oooconf env: MY_API", "secureNote": {"type": 0}, "notes": "plain-secret-1"},
    )
    created_id = created["id"]
    assert created["notes"] == "plain-secret-1"
    # Verify wire payload was encrypted (Type 2 EncString, never plaintext)
    post_req = [body for m, p, body in srv.requests if m == "POST" and p.endswith("/ciphers")][-1]
    assert post_req["notes"].startswith("2.")
    assert "plain-secret-1" not in json.dumps(post_req)

    updated = bw_cli.save_item(
        created_id,
        {"type": 2, "name": "oooconf env: MY_API", "secureNote": {"type": 0}, "notes": "plain-secret-2"},
    )
    assert updated["id"] == created_id
    assert updated["notes"] == "plain-secret-2"

    # 6. Lock wipes unlocked keys + access_token, keeps login config
    assert bw_cli.lock() == 0
    assert bw_cli.status()["status"] == "locked"
    locked_state, _ = bw_store.load_state()
    assert locked_state is not None
    assert locked_state.symmetric_key is None
    assert locked_state.private_key is None
    assert locked_state.org_keys == {}
    assert locked_state.access_token is None
    assert locked_state.client_id == srv.client_id

    # 7. BW_SESSION env override unlocks a locked vault in memory without re-entering master password
    env_with_session = {"BW_SESSION": sym_b64}
    assert bw_cli.status(env_with_session)["status"] == "unlocked"
    assert bw_cli.get_item("item-personal", "GH", env=env_with_session)["login"]["password"] == "ghp_real_secret_value"

    # 8. Logout wipes keyring, state file, and legacy bw-session file
    bw_cli.write_session("legacy-token")
    assert bw_cli.logout() == 0
    assert bw_cli.status()["status"] == "unauthenticated"
    assert fake_kr.data == {}
    assert not (home / ".config/ooodnakov/local/bw-session").exists()
    assert not (home / ".config/ooodnakov/local/bw-state.json").exists()


def test_password_login_argon2id_with_2fa_and_refresh_token(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path, keyring_off=True)
    srv = _FakeVaultwardenServer(
        kdf_config=bw_crypto.KdfConfig(kdf=bw_crypto.KDF_ARGON2ID, iterations=2, memory=16, parallelism=1),
        require_2fa=True,
        valid_2fa_code="112233",
    )
    srv.add_plaintext_cipher(
        "item-1",
        {"type": 2, "name": "ArgonNote", "notes": "argon-value", "secureNote": {"type": 0}},
    )
    monkeypatch.setattr(bw_cli.urllib.request, "urlopen", srv.urlopen)

    tf_calls: list[dict[str, Any]] = []

    def two_fa(providers: dict[str, Any]) -> tuple[int, str]:
        tf_calls.append(providers)
        return 0, "112233"

    assert (
        bw_cli.login_password(
            server=srv.server_url,
            email=srv.email,
            password=srv.password,
            two_factor_callback=two_fa,
        )
        == 0
    )
    assert len(tf_calls) == 1
    assert "0" in tf_calls[0]
    # Immediately unlocked after password login!
    assert bw_cli.status()["status"] == "unlocked"
    assert bw_cli.status()["storage"] == "file"

    # Expire access_token proactively and confirm refresh_token rotates seamlessly
    state, _ = bw_store.load_state()
    assert state is not None
    old_refresh = state.refresh_token
    state.expires_at = time.time() - 10
    bw_store.save_state(state)

    fetched = bw_cli.fetch_items({"item-1"})
    assert fetched["item-1"]["notes"] == "argon-value"

    refreshed_state, _ = bw_store.load_state()
    assert refreshed_state is not None
    assert refreshed_state.refresh_token != old_refresh


def test_headless_fleet_env_var_zero_touch_flow(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = _isolate(monkeypatch, tmp_path, keyring_off=True)
    srv = _FakeVaultwardenServer()
    srv.add_plaintext_cipher(
        "fleet-1",
        {"type": 2, "name": "FleetSecret", "notes": "zero-touch-secret", "secureNote": {"type": 0}},
    )
    monkeypatch.setattr(bw_cli.urllib.request, "urlopen", srv.urlopen)

    # Server URL configured via local bw-server file (no prior login or unlock!)
    bw_server_file = home / ".config/ooodnakov/local/bw-server"
    bw_server_file.parent.mkdir(parents=True)
    bw_server_file.write_text(f"# comment\n{srv.server_url}\n", encoding="utf-8")

    monkeypatch.setenv("BW_CLIENTID", srv.client_id)
    monkeypatch.setenv("BW_CLIENTSECRET", srv.client_secret)
    monkeypatch.setenv("BW_PASSWORD", srv.password)

    assert bw_cli.status()["status"] == "unlocked"
    assert bw_cli.status()["storage"] == "env"
    items = bw_cli.fetch_items({"fleet-1"})
    assert items["fleet-1"]["notes"] == "zero-touch-secret"
    # Headless flow must not write persistent state file unexpectedly
    assert not (home / ".config/ooodnakov/local/bw-state.json").exists()

    # Headless save_item also works zero-touch
    saved = bw_cli.save_item(None, {"type": 2, "name": "FleetWrite", "notes": "written-in-ci"})
    assert saved["notes"] == "written-in-ci"


def test_timeout_and_secret_redaction_on_errors(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path, keyring_off=True)
    srv = _FakeVaultwardenServer()
    monkeypatch.setattr(bw_cli.urllib.request, "urlopen", srv.urlopen)

    # Wrong client_secret must not appear in error message
    with pytest.raises(bw_cli.BitwardenError) as exc_info:
        bw_cli.login_apikey(
            {"BW_CLIENTID": srv.client_id, "BW_CLIENTSECRET": "super-secret-wrong-val"},
            server=srv.server_url,
        )
    assert "super-secret-wrong-val" not in str(exc_info.value)

    # Login properly, then wrong master password must not leak password in error
    assert (
        bw_cli.login_apikey({"BW_CLIENTID": srv.client_id, "BW_CLIENTSECRET": srv.client_secret}, server=srv.server_url)
        == 0
    )
    with pytest.raises(bw_cli.BitwardenError) as unlock_err:
        bw_cli.unlock_raw("definitely-wrong-master-pw")
    assert "definitely-wrong-master-pw" not in str(unlock_err.value)

    # Unlock then simulate timeout on get_item
    bw_cli.unlock_raw(srv.password, persist=True)

    def raise_timeout(request: Any, timeout: float = 30, context: Any = None) -> None:
        del request, timeout, context
        raise TimeoutError("timed out")

    monkeypatch.setattr(bw_cli.urllib.request, "urlopen", raise_timeout)
    with pytest.raises(bw_cli.BitwardenTimeout, match="timed out resolving MY_SECRET"):
        bw_cli.get_item("item-1", "MY_SECRET")


def test_unlocked_store_precedes_exported_bw_env_vars_and_locked_falls_back_to_headless(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _isolate(monkeypatch, tmp_path, keyring_off=False)
    fake_kr = _FakeKeyring()
    monkeypatch.setattr(bw_store.keyring, "get_password", fake_kr.get_password)
    monkeypatch.setattr(bw_store.keyring, "set_password", fake_kr.set_password)
    monkeypatch.setattr(bw_store.keyring, "delete_password", fake_kr.delete_password)

    srv = _FakeVaultwardenServer()
    srv.add_plaintext_cipher(
        "item-1",
        {"type": 2, "name": "CachedNote", "notes": "from-vault", "secureNote": {"type": 0}},
    )
    monkeypatch.setattr(bw_cli.urllib.request, "urlopen", srv.urlopen)

    # Login and unlock into keyring
    assert (
        bw_cli.login_apikey({"BW_CLIENTID": srv.client_id, "BW_CLIENTSECRET": srv.client_secret}, server=srv.server_url)
        == 0
    )
    bw_cli.unlock_raw(srv.password, persist=True)
    srv.requests.clear()

    # Export all three BW_* env vars (just like a normal shell after `env.zsh`/`env.ps1`)
    monkeypatch.setenv("BW_CLIENTID", srv.client_id)
    monkeypatch.setenv("BW_CLIENTSECRET", srv.client_secret)
    monkeypatch.setenv("BW_PASSWORD", srv.password)

    st = bw_cli.status()
    assert st["status"] == "unlocked"
    assert st["storage"] == "keyring"

    # Fetching items MUST use the cached keyring state directly — zero /connect/token or /accounts/profile calls!
    items = bw_cli.fetch_items({"item-1"})
    assert items["item-1"]["notes"] == "from-vault"
    paths = [path for _, path, _ in srv.requests]
    assert not any(p.endswith("/connect/token") for p in paths)
    assert not any(p.endswith("/accounts/profile") for p in paths)
    assert any(p.endswith("/sync") for p in paths)

    # Now lock the stored vault: both status() and fetch_items() must agree and use headless env!
    assert bw_cli.lock() == 0
    srv.requests.clear()
    st_locked_with_env = bw_cli.status()
    assert st_locked_with_env["status"] == "unlocked"
    assert st_locked_with_env["storage"] == "env"

    items_headless = bw_cli.fetch_items({"item-1"})
    assert items_headless["item-1"]["notes"] == "from-vault"
    headless_paths = [path for _, path, _ in srv.requests]
    assert any(p.endswith("/connect/token") for p in headless_paths)


def test_incomplete_kdf_in_token_response_falls_back_to_prelogin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _isolate(monkeypatch, tmp_path, keyring_off=True)
    srv = _FakeVaultwardenServer(
        kdf_config=bw_crypto.KdfConfig(kdf=bw_crypto.KDF_ARGON2ID, iterations=2, memory=16, parallelism=1)
    )

    orig_issue = srv._issue_token

    def issue_with_incomplete_kdf(*, with_refresh: bool) -> dict[str, Any]:
        body = orig_issue(with_refresh=with_refresh)
        # Simulate Argon2id Kdf=1 in token response without KdfMemory/KdfParallelism
        body["KdfMemory"] = None
        body["KdfParallelism"] = None
        return body

    monkeypatch.setattr(srv, "_issue_token", issue_with_incomplete_kdf)
    monkeypatch.setattr(bw_cli.urllib.request, "urlopen", srv.urlopen)

    assert (
        bw_cli.login_apikey(
            {"BW_CLIENTID": srv.client_id, "BW_CLIENTSECRET": srv.client_secret, "BW_PASSWORD": srv.password},
            server=srv.server_url,
        )
        == 0
    )
    assert any(path.endswith("/accounts/prelogin") for _, path, _ in srv.requests)
    assert bw_cli.status()["status"] == "unlocked"


def test_http_request_sends_bitwarden_client_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    captured_headers: dict[str, str] = {}

    class _FakeResponse:
        status = 200

        def read(self) -> bytes:
            return b"{}"

        def __enter__(self) -> _FakeResponse:
            return self

        def __exit__(self, *args: object) -> None:
            pass

    def fake_urlopen(req: bw_cli.urllib.request.Request, timeout: int, context: object) -> _FakeResponse:
        captured_headers.update({k.lower(): v for k, v in req.header_items()})
        return _FakeResponse()

    monkeypatch.setattr(bw_cli.urllib.request, "urlopen", fake_urlopen)
    status_code, payload = bw_cli._http_request("GET", "https://vault.example/api/sync")
    assert status_code == 200
    assert payload == {}
    assert captured_headers["bitwarden-client-name"] == "cli"
    assert captured_headers["bitwarden-client-version"] == bw_cli._CLIENT_VERSION
