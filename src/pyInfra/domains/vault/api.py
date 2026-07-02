"""Vault domain — encrypt/decrypt named values with STRICT write-through.

Every value is serialized, encrypted with the configured key provider, and stored
as a crypto envelope in ``vault_entries``. The vault is meaningless without a key,
so every method raises a clear error when encryption is not configured.
"""

from __future__ import annotations

import json
from typing import Any

from ...clock import now_ms
from ...crypto import decrypt, encrypt
from ...durability import STRICT
from ...errors import InfraError

_MISSING = object()


class VaultDomain:
    """Encrypted named-value store backed directly by SQLite (STRICT durability)."""

    default_durability = STRICT

    def __init__(self, infra: Any) -> None:
        self._infra = infra

    # ------------------------------------------------------------------
    def _provider(self):
        provider = getattr(self._infra, "_encryption", None)
        if provider is None:
            raise InfraError(
                "vault requires encryption to be configured; pass "
                "Infra(encryption=EncryptionConfig(...))."
            )
        return provider

    def put(self, name: str, value: Any) -> None:
        """Serialize, encrypt, and durably store ``value`` under ``name``."""
        provider = self._provider()
        plaintext = json.dumps(value).encode("utf-8")
        blob = encrypt(plaintext, provider)
        key_id = provider.current_key_id
        ts = now_ms()
        with self._infra._orchestrator.command():
            self._infra._store.execute(
                """
                INSERT INTO vault_entries(name, ciphertext, key_id, created_at, updated_at)
                VALUES(?, ?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    ciphertext=excluded.ciphertext,
                    key_id=excluded.key_id,
                    updated_at=excluded.updated_at
                """,
                (name, blob, key_id, ts, ts),
            )

    def get(self, name: str, default: Any = None) -> Any:
        """Load, decrypt, and deserialize ``name``; return ``default`` if missing."""
        provider = self._provider()
        with self._infra._orchestrator.command():
            row = self._infra._store.execute(
                "SELECT ciphertext FROM vault_entries WHERE name = ?", (name,)
            ).fetchone()
        if row is None:
            return default
        plaintext = decrypt(bytes(row["ciphertext"]), provider)
        return json.loads(plaintext.decode("utf-8"))

    def require(self, name: str) -> Any:
        """Like :meth:`get` but raise ``KeyError`` when ``name`` is absent."""
        result = self.get(name, _MISSING)
        if result is _MISSING:
            raise KeyError(f"vault entry not found: {name!r}")
        return result

    def has(self, name: str) -> bool:
        provider = self._provider()  # still requires encryption configured
        del provider
        with self._infra._orchestrator.command():
            row = self._infra._store.execute(
                "SELECT 1 FROM vault_entries WHERE name = ?", (name,)
            ).fetchone()
        return row is not None

    def delete(self, name: str) -> bool:
        self._provider()
        with self._infra._orchestrator.command():
            row = self._infra._store.execute(
                "SELECT 1 FROM vault_entries WHERE name = ?", (name,)
            ).fetchone()
            if row is None:
                return False
            self._infra._store.execute(
                "DELETE FROM vault_entries WHERE name = ?", (name,)
            )
        return True

    def list(self) -> list[str]:
        """Return entry NAMES only — never values or ciphertext."""
        self._provider()
        with self._infra._orchestrator.command():
            rows = self._infra._store.execute(
                "SELECT name FROM vault_entries ORDER BY name"
            ).fetchall()
        return [row["name"] for row in rows]

    def rotate(self) -> int:
        """Re-encrypt every entry under the current key. Returns the count moved."""
        provider = self._provider()
        current = provider.current_key_id
        ts = now_ms()
        moved = 0
        with self._infra._orchestrator.command():
            rows = self._infra._store.execute(
                "SELECT name, ciphertext, key_id FROM vault_entries"
            ).fetchall()
            for row in rows:
                if row["key_id"] == current:
                    continue
                plaintext = decrypt(bytes(row["ciphertext"]), provider)
                blob = encrypt(plaintext, provider)
                self._infra._store.execute(
                    "UPDATE vault_entries SET ciphertext=?, key_id=?, updated_at=? WHERE name=?",
                    (blob, current, ts, row["name"]),
                )
                moved += 1
        return moved
