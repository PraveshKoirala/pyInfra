"""Envelope AEAD primitive + key providers for encryption-at-rest.

This module is the only place that touches the optional ``cryptography`` library,
and it does so LAZILY: importing ``pyInfra`` (or even ``pyInfra.crypto``) must NOT
import ``cryptography``. The dependency is an OPTIONAL extra (``pyinfra-rt[crypto]``).
If it is unavailable, the AEAD functions raise :class:`CryptoUnavailableError`.

Envelope format (self-describing ciphertext blob, bytes)::

    magic(4) = b"PIE1" | key_id_len(1) | key_id(key_id_len) | nonce(12) | ciphertext+tag

AES-256-GCM, fresh random 12-byte nonce per ``encrypt`` (randomized: the same
plaintext encrypts to different ciphertext each time).
"""

from __future__ import annotations

import base64
import binascii
import os
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from .errors import CryptoUnavailableError, DecryptionError

MAGIC = b"PIE1"
NONCE_LEN = 12
KEY_LEN = 32  # AES-256
_HEADER_MIN = len(MAGIC) + 1  # magic + key_id_len byte


def crypto_available() -> bool:
    """Return True if the optional ``cryptography`` AES-GCM backend is importable."""
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: F401
    except Exception:
        return False
    return True


def _require_aesgcm():
    """Import and return the AESGCM class, or raise CryptoUnavailableError."""
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except Exception as exc:  # pragma: no cover - exercised via monkeypatch in tests
        raise CryptoUnavailableError(
            "The 'cryptography' package is required for encryption-at-rest. "
            "Install it with: pip install 'pyinfra-rt[crypto]'."
        ) from exc
    return AESGCM


# ---------------------------------------------------------------------------
# Key providers
# ---------------------------------------------------------------------------
@runtime_checkable
class KeyProvider(Protocol):
    """Selects AES-256 keys by id for encryption (current) and decryption (any)."""

    current_key_id: str

    def key(self, key_id: str) -> bytes:
        """Return the 32-byte key for ``key_id``; raise KeyError if unknown."""
        ...


class StaticKeyProvider:
    """In-memory key provider. ``keys`` maps key_id -> 32-byte key."""

    def __init__(self, keys: dict[str, bytes], current_key_id: str) -> None:
        if not keys:
            raise ValueError("StaticKeyProvider requires at least one key.")
        for key_id, raw in keys.items():
            if not isinstance(raw, (bytes, bytearray)) or len(raw) != KEY_LEN:
                raise ValueError(
                    f"key {key_id!r} must be exactly {KEY_LEN} bytes (AES-256)."
                )
        if current_key_id not in keys:
            raise ValueError(
                f"current_key_id {current_key_id!r} not present in keys."
            )
        self._keys: dict[str, bytes] = {k: bytes(v) for k, v in keys.items()}
        self.current_key_id = current_key_id

    def key(self, key_id: str) -> bytes:
        return self._keys[key_id]


def _decode_key_material(raw: str) -> bytes:
    """Decode a single 32-byte key from base64 or hex; raise on bad length/format."""
    raw = raw.strip()
    decoded: bytes | None = None
    # Try hex first only if it looks like hex of the right length (64 chars).
    if len(raw) == KEY_LEN * 2:
        try:
            decoded = bytes.fromhex(raw)
        except ValueError:
            decoded = None
    if decoded is None:
        # base64 (standard or urlsafe), tolerate missing padding.
        candidate = raw
        padding = (-len(candidate)) % 4
        candidate_padded = candidate + ("=" * padding)
        for decoder in (base64.b64decode, base64.urlsafe_b64decode):
            try:
                decoded = decoder(candidate_padded)
                break
            except (binascii.Error, ValueError):
                decoded = None
    if decoded is None:
        raise ValueError("key material is not valid base64 or hex.")
    if len(decoded) != KEY_LEN:
        raise ValueError(
            f"key material must decode to exactly {KEY_LEN} bytes (got {len(decoded)})."
        )
    return decoded


class EnvKeyProvider:
    """Reads keys from an environment variable.

    Accepts EITHER a single base64/hex 32-byte key (key_id defaults to ``"env"``)
    OR a multi-key form ``"id1:b64key1,id2:b64key2"`` where the current key id is
    the last declared id (override with ``current_key_id``).
    """

    def __init__(self, env_var: str = "PYINFRA_ENC_KEY",
                 current_key_id: str | None = None) -> None:
        value = os.environ.get(env_var)
        if not value:
            raise ValueError(
                f"environment variable {env_var!r} is unset or empty; "
                "cannot build EnvKeyProvider."
            )
        keys: dict[str, bytes] = {}
        last_id: str | None = None
        if ":" in value or "," in value:
            # multi-key form
            for part in value.split(","):
                part = part.strip()
                if not part:
                    continue
                if ":" not in part:
                    raise ValueError(
                        "multi-key PYINFRA_ENC_KEY entries must be 'id:key'."
                    )
                key_id, _, material = part.partition(":")
                key_id = key_id.strip()
                if not key_id:
                    raise ValueError("empty key_id in multi-key form.")
                keys[key_id] = _decode_key_material(material)
                last_id = key_id
        else:
            keys["env"] = _decode_key_material(value)
            last_id = "env"
        if not keys:
            raise ValueError("no keys parsed from environment variable.")
        chosen = current_key_id if current_key_id is not None else last_id
        if chosen not in keys:
            raise ValueError(f"current_key_id {chosen!r} not present in parsed keys.")
        self._keys = keys
        self.current_key_id = chosen  # type: ignore[assignment]

    def key(self, key_id: str) -> bytes:
        return self._keys[key_id]


# ---------------------------------------------------------------------------
# Encryption config (convenience builder)
# ---------------------------------------------------------------------------
@dataclass
class EncryptionConfig:
    """Convenience configuration for building a KeyProvider.

    Precedence: if ``key`` is given build a :class:`StaticKeyProvider`; else if
    ``provider`` is given use it; else build an :class:`EnvKeyProvider(env_var)`.
    """

    provider: KeyProvider | None = None
    key: bytes | str | None = None
    env_var: str = "PYINFRA_ENC_KEY"
    key_id: str = "k1"

    def build_provider(self) -> KeyProvider:
        if self.key is not None:
            raw = self.key
            if isinstance(raw, str):
                raw = _decode_key_material(raw)
            if not isinstance(raw, (bytes, bytearray)) or len(raw) != KEY_LEN:
                raise ValueError(
                    f"EncryptionConfig.key must be exactly {KEY_LEN} bytes (AES-256)."
                )
            return StaticKeyProvider({self.key_id: bytes(raw)}, self.key_id)
        if self.provider is not None:
            return self.provider
        return EnvKeyProvider(self.env_var)


# ---------------------------------------------------------------------------
# Envelope AEAD primitive
# ---------------------------------------------------------------------------
def is_encrypted(blob: bytes | bytearray) -> bool:
    """Return True if ``blob`` starts with the envelope magic ``b"PIE1"``."""
    return isinstance(blob, (bytes, bytearray)) and bytes(blob[:4]) == MAGIC


def _pack(key_id: str, nonce: bytes, ct: bytes) -> bytes:
    key_id_bytes = key_id.encode("ascii")
    if len(key_id_bytes) > 255:
        raise ValueError("key_id must be <= 255 ASCII bytes.")
    return b"".join((
        MAGIC,
        bytes((len(key_id_bytes),)),
        key_id_bytes,
        nonce,
        ct,
    ))


def _parse(blob: bytes) -> tuple[str, bytes, bytes]:
    """Parse an envelope into (key_id, nonce, ciphertext+tag). Raise DecryptionError."""
    if not is_encrypted(blob):
        raise DecryptionError("blob is not a pyInfra envelope (bad magic).")
    data = bytes(blob)
    if len(data) < _HEADER_MIN:
        raise DecryptionError("envelope truncated (no key_id length).")
    key_id_len = data[4]
    offset = _HEADER_MIN
    end_key_id = offset + key_id_len
    if len(data) < end_key_id + NONCE_LEN:
        raise DecryptionError("envelope truncated (key_id/nonce).")
    try:
        key_id = data[offset:end_key_id].decode("ascii")
    except UnicodeDecodeError as exc:
        raise DecryptionError("envelope key_id is not valid ASCII.") from exc
    nonce = data[end_key_id:end_key_id + NONCE_LEN]
    ct = data[end_key_id + NONCE_LEN:]
    if len(ct) < 16:  # GCM tag is 16 bytes; ciphertext+tag must be >= tag
        raise DecryptionError("envelope truncated (no ciphertext/tag).")
    return key_id, nonce, ct


def encrypt(plaintext: bytes, provider: KeyProvider, *, _nonce: bytes | None = None) -> bytes:
    """Encrypt ``plaintext`` under ``provider.current_key_id`` (AES-256-GCM).

    ``_nonce`` is a TEST-ONLY seam for known-answer tests; leave it None in
    production so a fresh random 12-byte nonce is generated per call.
    """
    AESGCM = _require_aesgcm()
    key_id = provider.current_key_id
    key = provider.key(key_id)
    if len(key) != KEY_LEN:
        raise ValueError(f"provider key for {key_id!r} is not {KEY_LEN} bytes.")
    nonce = _nonce if _nonce is not None else os.urandom(NONCE_LEN)
    if len(nonce) != NONCE_LEN:
        raise ValueError(f"nonce must be {NONCE_LEN} bytes.")
    ct = AESGCM(key).encrypt(nonce, bytes(plaintext), None)
    return _pack(key_id, nonce, ct)


def decrypt(blob: bytes, provider: KeyProvider) -> bytes:
    """Decrypt an envelope. Raise DecryptionError on tamper/wrong key/bad format."""
    AESGCM = _require_aesgcm()
    key_id, nonce, ct = _parse(blob)
    try:
        key = provider.key(key_id)
    except KeyError as exc:
        raise DecryptionError(f"unknown key_id {key_id!r}; cannot decrypt.") from exc
    if len(key) != KEY_LEN:
        raise DecryptionError(f"key for {key_id!r} is not {KEY_LEN} bytes.")
    try:
        return AESGCM(key).decrypt(nonce, ct, None)
    except Exception as exc:
        raise DecryptionError(
            "decryption failed (tampered ciphertext, wrong key, or corrupt blob)."
        ) from exc
