"""Bitwarden / Vaultwarden cryptographic primitives and cipher codec.

Implements the exact Bitwarden client cryptography specification:
- KDF: PBKDF2-HMAC-SHA256 (kdf=0) and Argon2id (kdf=1)
- Master password hash: base64(PBKDF2-HMAC-SHA256(master_key, password, 1, 32))
- Master key stretching: HKDF-Expand-only (RFC 5869 Expand, NO Extract) for `enc` & `mac`
- EncString parsing, verification, decryption, and encryption:
  - Type 2: AES-256-CBC + HMAC-SHA256 (verify-then-decrypt with constant-time compare)
  - Type 0: AES-256-CBC (legacy read-only support)
  - Type 4: RSA-2048 OAEP-SHA1 (organization symmetric keys via PKCS#8 private key)
  - Type 3: RSA-2048 OAEP-SHA256 (optional RSA variant)
- Cipher decryption and encryption matching Bitwarden API and `oooconf` item shapes.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from argon2.low_level import Type as Argon2Type
from argon2.low_level import hash_secret_raw
from cryptography.hazmat.primitives import hashes, padding, serialization
from cryptography.hazmat.primitives.asymmetric import padding as asym_padding
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.hkdf import HKDFExpand

KDF_PBKDF2 = 0
KDF_ARGON2ID = 1

ENC_TYPE_AES_CBC_256_B64 = 0
ENC_TYPE_AES_CBC_256_HMAC_SHA256_B64 = 2
ENC_TYPE_RSA_2048_OAEP_SHA256_B64 = 3
ENC_TYPE_RSA_2048_OAEP_SHA1_B64 = 4


class BitwardenCryptoError(RuntimeError):
    """Cryptographic derivation, MAC verification, or cipher decode failed."""


@dataclass(frozen=True)
class KdfConfig:
    """Bitwarden prelogin KDF parameters."""

    kdf: int
    iterations: int
    memory: int | None = None
    parallelism: int | None = None


@dataclass(frozen=True)
class SymmetricKey:
    """64-byte Bitwarden symmetric key (32-byte encryption key + 32-byte MAC key).

    Legacy Type-0-only accounts may carry a 32-byte encryption key with an empty MAC key.
    """

    enc_key: bytes
    mac_key: bytes

    def __post_init__(self) -> None:
        if len(self.enc_key) != 32:
            raise BitwardenCryptoError(f"Invalid encryption key length: expected 32 bytes, got {len(self.enc_key)}")
        if len(self.mac_key) not in {0, 32}:
            raise BitwardenCryptoError(f"Invalid MAC key length: expected 0 or 32 bytes, got {len(self.mac_key)}")

    def to_bytes(self) -> bytes:
        return self.enc_key + self.mac_key

    def to_b64(self) -> str:
        return base64.b64encode(self.to_bytes()).decode("ascii")

    @classmethod
    def from_bytes(cls, raw: bytes) -> SymmetricKey:
        if len(raw) == 64:
            return cls(enc_key=raw[:32], mac_key=raw[32:])
        if len(raw) == 32:
            return cls(enc_key=raw, mac_key=b"")
        raise BitwardenCryptoError(f"Invalid symmetric key length: expected 32 or 64 bytes, got {len(raw)}")

    @classmethod
    def from_b64(cls, encoded: str) -> SymmetricKey:
        try:
            raw = base64.b64decode(encoded.strip(), validate=True)
        except Exception as exc:
            raise BitwardenCryptoError("Invalid base64 symmetric key") from exc
        return cls.from_bytes(raw)


def get_ci(data: Mapping[str, Any], *names: str, default: Any = None) -> Any:
    """Look up the first present key in `data` across camelCase/PascalCase variants."""
    for name in names:
        if name in data:
            return data[name]
    lowered = {k.lower(): v for k, v in data.items()}
    for name in names:
        low = name.lower()
        if low in lowered:
            return lowered[low]
    return default


def parse_kdf_config(data: Mapping[str, Any]) -> KdfConfig:
    """Parse prelogin/token KDF parameters (accepting camelCase and PascalCase keys)."""
    raw_kdf = get_ci(data, "kdf", "Kdf", default=KDF_PBKDF2)
    raw_iter = get_ci(data, "kdfIterations", "KdfIterations")
    raw_mem = get_ci(data, "kdfMemory", "KdfMemory")
    raw_par = get_ci(data, "kdfParallelism", "KdfParallelism")

    if raw_kdf is None:
        raw_kdf = KDF_PBKDF2
    try:
        kdf = int(raw_kdf)
    except (TypeError, ValueError) as exc:
        raise BitwardenCryptoError(f"Invalid KDF identifier: {raw_kdf!r}") from exc

    if kdf not in {KDF_PBKDF2, KDF_ARGON2ID}:
        raise BitwardenCryptoError(f"Unsupported Bitwarden KDF type: {kdf}")

    if raw_iter is None:
        raise BitwardenCryptoError("Missing KDF iterations parameter from server")
    try:
        iterations = int(raw_iter)
    except (TypeError, ValueError) as exc:
        raise BitwardenCryptoError(f"Invalid KDF iterations value: {raw_iter!r}") from exc
    if iterations < 1:
        raise BitwardenCryptoError(f"KDF iterations must be positive, got {iterations}")

    memory: int | None = None
    parallelism: int | None = None
    if kdf == KDF_ARGON2ID:
        if raw_mem is None or raw_par is None:
            raise BitwardenCryptoError("Argon2id KDF requires kdfMemory and kdfParallelism")
        try:
            memory = int(raw_mem)
            parallelism = int(raw_par)
        except (TypeError, ValueError) as exc:
            raise BitwardenCryptoError("Invalid Argon2id KDF parameters") from exc
        if memory < 1 or parallelism < 1:
            raise BitwardenCryptoError("Argon2id kdfMemory and kdfParallelism must be positive")
    else:
        if raw_mem is not None:
            memory = int(raw_mem)
        if raw_par is not None:
            parallelism = int(raw_par)

    return KdfConfig(kdf=kdf, iterations=iterations, memory=memory, parallelism=parallelism)


def derive_master_key(password: str, email: str, kdf_config: KdfConfig) -> bytes:
    """Derive the 32-byte Bitwarden master key from password, email, and KDF config."""
    normalized_email = email.strip().lower().encode("utf-8")
    password_bytes = password.encode("utf-8")

    if kdf_config.kdf == KDF_PBKDF2:
        return hashlib.pbkdf2_hmac(
            "sha256",
            password_bytes,
            normalized_email,
            kdf_config.iterations,
            dklen=32,
        )

    if kdf_config.kdf == KDF_ARGON2ID:
        if kdf_config.memory is None or kdf_config.parallelism is None:
            raise BitwardenCryptoError("Argon2id KDF requires memory and parallelism")
        salt = hashlib.sha256(normalized_email).digest()
        return hash_secret_raw(
            secret=password_bytes,
            salt=salt,
            time_cost=kdf_config.iterations,
            memory_cost=kdf_config.memory * 1024,
            parallelism=kdf_config.parallelism,
            hash_len=32,
            type=Argon2Type.ID,
        )

    raise BitwardenCryptoError(f"Unsupported Bitwarden KDF type: {kdf_config.kdf}")


def derive_master_password_hash(master_key: bytes, password: str) -> str:
    """Derive the base64 master password hash sent to `/identity/connect/token`."""
    if len(master_key) != 32:
        raise BitwardenCryptoError(f"Master key must be 32 bytes, got {len(master_key)}")
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        master_key,
        password.encode("utf-8"),
        1,
        dklen=32,
    )
    return base64.b64encode(digest).decode("ascii")


def stretch_master_key(master_key: bytes) -> SymmetricKey:
    """Stretch the 32-byte master key into a 64-byte SymmetricKey using HKDF-Expand ONLY."""
    if len(master_key) != 32:
        raise BitwardenCryptoError(f"Master key must be 32 bytes, got {len(master_key)}")
    enc_key = HKDFExpand(
        algorithm=hashes.SHA256(),
        length=32,
        info=b"enc",
    ).derive(master_key)
    mac_key = HKDFExpand(
        algorithm=hashes.SHA256(),
        length=32,
        info=b"mac",
    ).derive(master_key)
    return SymmetricKey(enc_key=enc_key, mac_key=mac_key)


def _b64_decode(data: str, label: str) -> bytes:
    try:
        return base64.b64decode(data, validate=True)
    except Exception as exc:
        raise BitwardenCryptoError(f"Invalid base64 in EncString {label}") from exc


def parse_enc_string(enc_string: str) -> tuple[int, list[str]]:
    """Parse a Bitwarden EncString `<type>.<part1>|<part2>...` into `(enc_type, parts)`."""
    if "." not in enc_string:
        raise BitwardenCryptoError("Malformed EncString: missing type prefix")
    type_str, payload = enc_string.split(".", 1)
    try:
        enc_type = int(type_str)
    except ValueError as exc:
        raise BitwardenCryptoError(f"Malformed EncString type: {type_str!r}") from exc
    if not payload:
        raise BitwardenCryptoError("Malformed EncString: empty payload")
    return enc_type, payload.split("|")


def _aes_cbc_decrypt(ciphertext: bytes, iv: bytes, enc_key: bytes) -> bytes:
    if len(iv) != 16:
        raise BitwardenCryptoError(f"Invalid AES IV length: expected 16 bytes, got {len(iv)}")
    if not ciphertext or len(ciphertext) % 16 != 0:
        raise BitwardenCryptoError("Invalid AES-CBC ciphertext length")
    try:
        decryptor = Cipher(algorithms.AES(enc_key), modes.CBC(iv)).decryptor()
        padded = decryptor.update(ciphertext) + decryptor.finalize()
        unpadder = padding.PKCS7(128).unpadder()
        return unpadder.update(padded) + unpadder.finalize()
    except Exception as exc:
        raise BitwardenCryptoError("AES-256-CBC decryption or PKCS7 unpadding failed") from exc


def decrypt_bytes(enc_string: str, key: SymmetricKey) -> bytes:
    """Decrypt a symmetric Bitwarden EncString (Type 2 or legacy Type 0) to raw bytes."""
    enc_type, parts = parse_enc_string(enc_string)

    if enc_type == ENC_TYPE_AES_CBC_256_HMAC_SHA256_B64:
        if len(parts) != 3:
            raise BitwardenCryptoError(f"Type 2 EncString requires 3 parts, got {len(parts)}")
        if len(key.mac_key) != 32:
            raise BitwardenCryptoError("Type 2 EncString requires a 32-byte MAC key")
        iv = _b64_decode(parts[0], "iv")
        ciphertext = _b64_decode(parts[1], "ciphertext")
        mac = _b64_decode(parts[2], "mac")
        if len(iv) != 16:
            raise BitwardenCryptoError(f"Invalid IV length: expected 16 bytes, got {len(iv)}")
        if len(mac) != 32:
            raise BitwardenCryptoError(f"Invalid MAC length: expected 32 bytes, got {len(mac)}")
        expected_mac = hmac.new(key.mac_key, iv + ciphertext, hashlib.sha256).digest()
        if not hmac.compare_digest(expected_mac, mac):
            raise BitwardenCryptoError("EncString MAC verification failed (wrong password or corrupted data)")
        return _aes_cbc_decrypt(ciphertext, iv, key.enc_key)

    if enc_type == ENC_TYPE_AES_CBC_256_B64:
        if len(parts) != 2:
            raise BitwardenCryptoError(f"Type 0 EncString requires 2 parts, got {len(parts)}")
        iv = _b64_decode(parts[0], "iv")
        ciphertext = _b64_decode(parts[1], "ciphertext")
        return _aes_cbc_decrypt(ciphertext, iv, key.enc_key)

    raise BitwardenCryptoError(f"Unsupported symmetric EncString type: {enc_type}")


def decrypt_string(enc_string: str, key: SymmetricKey) -> str:
    """Decrypt a symmetric EncString and decode as UTF-8."""
    raw = decrypt_bytes(enc_string, key)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BitwardenCryptoError("Decrypted EncString payload is not valid UTF-8") from exc


def encrypt_bytes(plaintext: bytes, key: SymmetricKey, *, iv: bytes | None = None) -> str:
    """Encrypt raw bytes into a Type 2 EncString (`2.<b64_iv>|<b64_ct>|<b64_mac>`)."""
    if len(key.mac_key) != 32:
        raise BitwardenCryptoError("Type 2 encryption requires a 32-byte MAC key")
    actual_iv = os.urandom(16) if iv is None else iv
    if len(actual_iv) != 16:
        raise BitwardenCryptoError(f"IV must be 16 bytes, got {len(actual_iv)}")

    padder = padding.PKCS7(128).padder()
    padded = padder.update(plaintext) + padder.finalize()
    encryptor = Cipher(algorithms.AES(key.enc_key), modes.CBC(actual_iv)).encryptor()
    ciphertext = encryptor.update(padded) + encryptor.finalize()
    mac = hmac.new(key.mac_key, actual_iv + ciphertext, hashlib.sha256).digest()

    iv_b64 = base64.b64encode(actual_iv).decode("ascii")
    ct_b64 = base64.b64encode(ciphertext).decode("ascii")
    mac_b64 = base64.b64encode(mac).decode("ascii")
    return f"2.{iv_b64}|{ct_b64}|{mac_b64}"


def encrypt_string(plaintext: str, key: SymmetricKey, *, iv: bytes | None = None) -> str:
    """Encrypt a UTF-8 string into a Type 2 EncString."""
    return encrypt_bytes(plaintext.encode("utf-8"), key, iv=iv)


def decrypt_symmetric_key(enc_key_string: str, parent_key: SymmetricKey) -> SymmetricKey:
    """Decrypt a protected user/cipher symmetric key using `parent_key`."""
    raw = decrypt_bytes(enc_key_string, parent_key)
    return SymmetricKey.from_bytes(raw)


def decrypt_private_key(enc_private_key: str, user_key: SymmetricKey) -> bytes:
    """Decrypt `profile.privateKey` (PKCS#8 DER) with the user's symmetric key."""
    return decrypt_bytes(enc_private_key, user_key)


def decrypt_rsa_bytes(enc_string: str, private_key_der: bytes) -> bytes:
    """Decrypt a Type 4 (RSA-OAEP-SHA1) or Type 3 (RSA-OAEP-SHA256) EncString."""
    enc_type, parts = parse_enc_string(enc_string)
    if enc_type not in {ENC_TYPE_RSA_2048_OAEP_SHA1_B64, ENC_TYPE_RSA_2048_OAEP_SHA256_B64}:
        raise BitwardenCryptoError(f"Unsupported RSA EncString type: {enc_type}")
    if len(parts) < 1:
        raise BitwardenCryptoError("Malformed RSA EncString")
    ciphertext = _b64_decode(parts[0], "rsa ciphertext")

    try:
        loaded = serialization.load_der_private_key(private_key_der, password=None)
    except Exception as exc:
        raise BitwardenCryptoError("Failed to load PKCS#8 RSA private key") from exc
    if not isinstance(loaded, RSAPrivateKey):
        raise BitwardenCryptoError("Profile private key is not an RSA private key")

    # Bitwarden Type 4 EncString protocol mandates RSA-OAEP-SHA1 for legacy org keys.
    hash_alg: hashes.HashAlgorithm = (
        hashes.SHA1()  # nosec B303
        if enc_type == ENC_TYPE_RSA_2048_OAEP_SHA1_B64
        else hashes.SHA256()
    )
    try:
        return loaded.decrypt(
            ciphertext,
            asym_padding.OAEP(
                mgf=asym_padding.MGF1(algorithm=hash_alg),
                algorithm=hash_alg,
                label=None,
            ),
        )
    except Exception as exc:
        raise BitwardenCryptoError("RSA-OAEP decryption failed") from exc


def decrypt_org_key(enc_org_key: str, private_key_der: bytes) -> SymmetricKey:
    """Decrypt an organization's Type 4/3 RSA-encrypted symmetric key."""
    raw = decrypt_rsa_bytes(enc_org_key, private_key_der)
    return SymmetricKey.from_bytes(raw)


def decrypt_org_keys(
    organizations: list[Mapping[str, Any]] | None,
    private_key_der: bytes | None,
) -> dict[str, SymmetricKey]:
    """Decrypt all available organization keys from a Bitwarden profile."""
    if not organizations or not private_key_der:
        return {}
    result: dict[str, SymmetricKey] = {}
    for org in organizations:
        if not isinstance(org, Mapping):
            continue
        org_id = get_ci(org, "id", "Id")
        enc_key = get_ci(org, "key", "Key")
        if not org_id or not enc_key:
            continue
        result[str(org_id)] = decrypt_org_key(str(enc_key), private_key_der)
    return result


def _decrypt_optional_str(value: Any, key: SymmetricKey) -> str | None:
    if value is None:
        return None
    text = str(value)
    if not text:
        return ""
    return decrypt_string(text, key)


def _encrypt_optional_str(value: Any, key: SymmetricKey) -> str | None:
    if value is None:
        return None
    return encrypt_string(str(value), key)


def decrypt_cipher(
    cipher: Mapping[str, Any],
    user_key: SymmetricKey,
    org_keys: Mapping[str, SymmetricKey] | None = None,
) -> dict[str, Any]:
    """Decrypt a Bitwarden API cipher dict into the normalized plaintext item dict."""
    org_id = get_ci(cipher, "organizationId", "OrganizationId")
    if org_id:
        if not org_keys or str(org_id) not in org_keys:
            raise BitwardenCryptoError(f"Missing organization key for organization {org_id}")
        base_key = org_keys[str(org_id)]
    else:
        base_key = user_key

    # Modern Bitwarden/Vaultwarden supports optional per-cipher symmetric keys.
    cipher_key_enc = get_ci(cipher, "key", "Key")
    item_key = decrypt_symmetric_key(str(cipher_key_enc), base_key) if cipher_key_enc else base_key

    result: dict[str, Any] = {
        "id": get_ci(cipher, "id", "Id"),
        "organizationId": org_id,
        "folderId": get_ci(cipher, "folderId", "FolderId"),
        "type": get_ci(cipher, "type", "Type"),
        "name": _decrypt_optional_str(get_ci(cipher, "name", "Name"), item_key),
        "notes": _decrypt_optional_str(get_ci(cipher, "notes", "Notes"), item_key),
        "favorite": bool(get_ci(cipher, "favorite", "Favorite", default=False)),
        "reprompt": get_ci(cipher, "reprompt", "Reprompt", default=0),
    }

    deleted_date = get_ci(cipher, "deletedDate", "DeletedDate")
    if deleted_date is not None:
        result["deletedDate"] = deleted_date

    collection_ids = get_ci(cipher, "collectionIds", "CollectionIds")
    if collection_ids is not None:
        result["collectionIds"] = list(collection_ids)

    raw_login = get_ci(cipher, "login", "Login")
    if isinstance(raw_login, Mapping):
        raw_uris = get_ci(raw_login, "uris", "Uris") or []
        uris: list[dict[str, Any]] = []
        for entry in raw_uris:
            if not isinstance(entry, Mapping):
                continue
            uris.append(
                {
                    "uri": _decrypt_optional_str(get_ci(entry, "uri", "Uri"), item_key),
                    "match": get_ci(entry, "match", "Match"),
                }
            )
        result["login"] = {
            "username": _decrypt_optional_str(get_ci(raw_login, "username", "Username"), item_key),
            "password": _decrypt_optional_str(get_ci(raw_login, "password", "Password"), item_key),
            "totp": _decrypt_optional_str(get_ci(raw_login, "totp", "Totp"), item_key),
            "uris": uris,
        }

    raw_secure_note = get_ci(cipher, "secureNote", "SecureNote")
    if isinstance(raw_secure_note, Mapping):
        result["secureNote"] = {"type": get_ci(raw_secure_note, "type", "Type", default=0)}

    raw_fields = get_ci(cipher, "fields", "Fields")
    if raw_fields is not None:
        fields: list[dict[str, Any]] = []
        for field in raw_fields:
            if not isinstance(field, Mapping):
                continue
            fields.append(
                {
                    "name": _decrypt_optional_str(get_ci(field, "name", "Name"), item_key),
                    "value": _decrypt_optional_str(get_ci(field, "value", "Value"), item_key),
                    "type": get_ci(field, "type", "Type", default=0),
                }
            )
        result["fields"] = fields

    return result


def encrypt_cipher(
    item: Mapping[str, Any],
    user_key: SymmetricKey,
    org_keys: Mapping[str, SymmetricKey] | None = None,
) -> dict[str, Any]:
    """Encrypt a plaintext item dict into a Bitwarden API cipher payload."""
    org_id = item.get("organizationId")
    if org_id:
        if not org_keys or str(org_id) not in org_keys:
            raise BitwardenCryptoError(f"Missing organization key for organization {org_id}")
        key = org_keys[str(org_id)]
    else:
        key = user_key

    cipher_type = int(item.get("type", 2))
    payload: dict[str, Any] = {
        "type": cipher_type,
        "organizationId": org_id,
        "folderId": item.get("folderId"),
        "name": _encrypt_optional_str(item.get("name"), key),
        "notes": _encrypt_optional_str(item.get("notes"), key),
        "favorite": bool(item.get("favorite", False)),
        "reprompt": int(item.get("reprompt", 0)),
    }

    if "login" in item and item["login"] is not None:
        login = item["login"]
        uris_out: list[dict[str, Any]] = []
        for entry in login.get("uris") or []:
            uris_out.append(
                {
                    "uri": _encrypt_optional_str(entry.get("uri"), key),
                    "match": entry.get("match"),
                }
            )
        payload["login"] = {
            "username": _encrypt_optional_str(login.get("username"), key),
            "password": _encrypt_optional_str(login.get("password"), key),
            "totp": _encrypt_optional_str(login.get("totp"), key),
            "uris": uris_out,
        }

    if "secureNote" in item and item["secureNote"] is not None:
        payload["secureNote"] = {"type": int(item["secureNote"].get("type", 0))}
    elif cipher_type == 2:
        payload["secureNote"] = {"type": 0}

    if "fields" in item and item["fields"] is not None:
        fields_out: list[dict[str, Any]] = []
        for field in item["fields"]:
            fields_out.append(
                {
                    "name": _encrypt_optional_str(field.get("name"), key),
                    "value": _encrypt_optional_str(field.get("value"), key),
                    "type": int(field.get("type", 0)),
                }
            )
        payload["fields"] = fields_out

    return payload
