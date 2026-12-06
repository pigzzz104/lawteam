"""Symmetric encryption helpers for Agent provider API keys.

Uses Fernet (AES-128-CBC + HMAC-SHA256) with a deterministic 32-byte key
derived via SHA-256 domain separation from the application's configured secret.
Plaintext API keys must never be stored in the database or returned by APIs.
"""

from __future__ import annotations

import base64
import hashlib
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken

from app.config import Settings, get_settings

_CIPHER_PREFIX = "enc:v1:"
_KEY_DERIVATION_DOMAIN = b"lawteam-os:agent-api-key-fernet:v1:"


class ApiKeyCryptoError(ValueError):
    """Raised when an encrypted API key cannot be decrypted or verified."""


def derive_fernet_key(
    secret: Optional[str] = None,
    *,
    settings: Optional[Settings] = None,
) -> bytes:
    """Derive a URL-safe base64 32-byte Fernet key from configured secret material."""
    raw_secret = secret if secret is not None else (settings or get_settings()).jwt_secret_key
    material = (raw_secret or "").strip()
    if not material:
        raise ApiKeyCryptoError("缺少应用加密密钥配置，无法派生 API Key 加密密钥")
    digest = hashlib.sha256(_KEY_DERIVATION_DOMAIN + material.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest)


def _get_fernet(*, settings: Optional[Settings] = None) -> Fernet:
    return Fernet(derive_fernet_key(settings=settings))


def is_encrypted_api_key(value: Optional[str]) -> bool:
    """Return True if the value is marked with our Fernet ciphertext prefix."""
    return isinstance(value, str) and value.startswith(_CIPHER_PREFIX) and len(value) > len(
        _CIPHER_PREFIX
    )


def encrypt_api_key(plaintext: str, *, settings: Optional[Settings] = None) -> str:
    """Encrypt a plaintext API key into a prefixed Fernet token."""
    clean = (plaintext or "").strip()
    if not clean:
        return ""
    token = _get_fernet(settings=settings).encrypt(clean.encode("utf-8")).decode("ascii")
    return f"{_CIPHER_PREFIX}{token}"


def decrypt_api_key(ciphertext: str, *, settings: Optional[Settings] = None) -> str:
    """Decrypt a prefixed (or raw) Fernet token back into the plaintext API key."""
    clean = (ciphertext or "").strip()
    if not clean:
        return ""
    token = clean[len(_CIPHER_PREFIX) :] if clean.startswith(_CIPHER_PREFIX) else clean
    try:
        raw = _get_fernet(settings=settings).decrypt(token.encode("ascii"))
    except (InvalidToken, ValueError, UnicodeEncodeError) as exc:
        raise ApiKeyCryptoError("API Key 解密失败，请重新配置密钥或检查 JWT_SECRET_KEY") from exc
    return raw.decode("utf-8")


def mask_api_key(plaintext: str) -> str:
    """Return a non-reversible masked hint for admin UI display."""
    clean = (plaintext or "").strip()
    if not clean:
        return ""
    if len(clean) <= 8:
        return "****"
    return f"{clean[:4]}****{clean[-4:]}"
