"""
vault.py — Encrypted key vault (pure stdlib, no external crypto deps).
AES-CTR emulation via SHA-256 keystream + HMAC-SHA256 integrity check.
"""

from __future__ import annotations

import hashlib
import hmac as _hmac
import json
import os

from .config import CONFIG_DIR, CONFIG_FILE, VAULT_MAGIC


# ── Crypto primitives ─────────────────────────────────────────────────────────

def _pbkdf2(password: str, salt: bytes, iterations: int = 310_000, dklen: int = 32) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations, dklen)


def _aes_ctr_crypt(key: bytes, nonce: bytes, data: bytes) -> bytes:
    """AES-CTR emulation via SHA-256 keystream blocks (XOR cipher)."""
    out, counter = bytearray(), 0
    for i in range(0, len(data), 32):
        ks    = hashlib.sha256(key + nonce + counter.to_bytes(8, "big")).digest()
        chunk = data[i:i + 32]
        out.extend(b ^ k for b, k in zip(chunk, ks))
        counter += 1
    return bytes(out)


# ── Low-level vault I/O ───────────────────────────────────────────────────────

def _write_vault(data: dict, password: str) -> None:
    plaintext = json.dumps(data).encode()
    salt      = os.urandom(16)
    nonce     = os.urandom(16)
    dk        = _pbkdf2(password, salt)
    ct        = _aes_ctr_crypt(dk, nonce, plaintext)
    tag       = _hmac.new(dk, ct, hashlib.sha256).digest()
    os.makedirs(CONFIG_DIR, exist_ok=True)
    with open(CONFIG_FILE, "wb") as f:
        f.write(VAULT_MAGIC + salt + nonce + tag + ct)


def _read_vault(password: str) -> dict | None:
    """Returns dict on success, None on wrong password / corrupt / missing."""
    try:
        with open(CONFIG_FILE, "rb") as f:
            raw = f.read()
        if raw[:8] != VAULT_MAGIC:
            return None
        salt, nonce, tag, ct = raw[8:24], raw[24:40], raw[40:72], raw[72:]
        dk = _pbkdf2(password, salt)
        if not _hmac.compare_digest(_hmac.new(dk, ct, hashlib.sha256).digest(), tag):
            return None
        return json.loads(_aes_ctr_crypt(dk, nonce, ct).decode())
    except Exception:
        return None


# ── Public VaultManager ───────────────────────────────────────────────────────

class VaultManager:
    """High-level vault operations. All methods return clear status."""

    @staticmethod
    def exists() -> bool:
        return os.path.isfile(CONFIG_FILE)

    @staticmethod
    def load_keys(provider_key: str, password: str) -> list[str] | None:
        """
        Returns:
            list[str]  — keys (may be empty if provider not in vault)
            None       — wrong password or corrupt vault
        """
        data = _read_vault(password)
        if data is None:
            return None
        return data.get(provider_key, [])

    @staticmethod
    def save_keys(provider_key: str, keys: list[str], password: str) -> bool:
        """
        Merges keys into vault. Returns False if vault exists but password is wrong.
        """
        if VaultManager.exists():
            existing = _read_vault(password)
            if existing is None:
                return False
        else:
            existing = {}
        existing[provider_key] = keys
        _write_vault(existing, password)
        return True

    @staticmethod
    def delete_provider(provider_key: str, password: str) -> bool:
        data = _read_vault(password)
        if data is None or provider_key not in data:
            return False
        del data[provider_key]
        _write_vault(data, password)
        return True

    @staticmethod
    def load_all(password: str) -> dict | None:
        """Returns full vault dict or None on auth failure."""
        return _read_vault(password)

    @staticmethod
    def save_all(data: dict, password: str) -> None:
        _write_vault(data, password)

    @staticmethod
    def change_password(old_password: str, new_password: str) -> bool:
        data = _read_vault(old_password)
        if data is None:
            return False
        _write_vault(data, new_password)
        return True
