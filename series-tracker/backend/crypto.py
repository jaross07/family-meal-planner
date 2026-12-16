"""Fernet encryption helpers for app_settings secrets."""

from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken


class SettingsCryptoError(ValueError):
    """Raised when encryption key is missing/invalid or ciphertext fails verification."""


def _build_fernet(encryption_key: str) -> Fernet:
    key = (encryption_key or "").strip()
    if not key:
        raise SettingsCryptoError("SETTINGS_ENCRYPTION_KEY is not configured")
    try:
        return Fernet(key.encode("utf-8"))
    except Exception as exc:
        raise SettingsCryptoError("Invalid SETTINGS_ENCRYPTION_KEY format") from exc


def encrypt_secret(plaintext: str, encryption_key: str) -> str:
    """Encrypt a secret value using Fernet."""
    fernet = _build_fernet(encryption_key)
    return fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")


def decrypt_secret(ciphertext: str, encryption_key: str) -> str:
    """Decrypt a Fernet-encrypted secret value."""
    fernet = _build_fernet(encryption_key)
    try:
        return fernet.decrypt(ciphertext.encode("utf-8")).decode("utf-8")
    except InvalidToken as exc:
        raise SettingsCryptoError("Failed to decrypt app_settings value with configured key") from exc
