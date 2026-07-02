"""API Keys domain.

Secure API key management. Keys shown once, stored only as SHA-256 hash.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from typing import Any
from uuid import uuid4

from ...clock import now_ms


class APIKeysDomain:
    """Issue, validate, and revoke API keys."""

    def __init__(self, infra: Any) -> None:
        self._infra = infra

    def create(
        self,
        owner_id: str,
        *,
        name: str | None = None,
        scopes: list[str] | None = None,
        expires_at: int | None = None,
    ) -> dict:
        raw_key = "pyinfra_" + secrets.token_urlsafe(32)
        key_hash = hashlib.sha256(raw_key.encode()).hexdigest()
        timestamp = now_ms()
        key_id = uuid4().hex
        scopes_json = json.dumps(scopes) if scopes is not None else None
        with self._infra._orchestrator.command():
            self._infra._store.execute(
                """
                INSERT INTO api_keys(id, owner_id, name, key_hash, scopes, revoked, last_used_at, expires_at, created_at, updated_at)
                VALUES(?, ?, ?, ?, ?, 0, NULL, ?, ?, ?)
                """,
                (key_id, owner_id, name, key_hash, scopes_json, expires_at, timestamp, timestamp),
            )
        return {
            "id": key_id,
            "key": raw_key,
            "owner_id": owner_id,
            "name": name,
            "scopes": scopes,
            "created_at": timestamp,
            "expires_at": expires_at,
        }

    def validate(self, raw_key: str) -> dict | None:
        candidate_hash = hashlib.sha256(raw_key.encode()).hexdigest()
        with self._infra._orchestrator.command():
            row = self._infra._store.execute(
                "SELECT * FROM api_keys WHERE key_hash = ? AND revoked = 0",
                (candidate_hash,),
            ).fetchone()
            if row is None:
                return None
            row = dict(row)
            if row["expires_at"] and row["expires_at"] < now_ms():
                return None
            self._infra._store.execute(
                "UPDATE api_keys SET last_used_at = ? WHERE id = ?",
                (now_ms(), row["id"]),
            )
            return self._row_to_dict(row)

    def revoke(self, key_id: str) -> bool:
        with self._infra._orchestrator.command():
            row = self._infra._store.execute(
                "SELECT id FROM api_keys WHERE id = ?", (key_id,)
            ).fetchone()
            if row is None:
                return False
            self._infra._store.execute(
                "UPDATE api_keys SET revoked = 1, updated_at = ? WHERE id = ?",
                (now_ms(), key_id),
            )
            return True

    def rotate(self, key_id: str) -> dict:
        with self._infra._orchestrator.command():
            row = self._infra._store.execute(
                "SELECT * FROM api_keys WHERE id = ?", (key_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown key id: {key_id}")
            row = dict(row)
            # Revoke old key
            self._infra._store.execute(
                "UPDATE api_keys SET revoked = 1, updated_at = ? WHERE id = ?",
                (now_ms(), key_id),
            )
            scopes = json.loads(row["scopes"]) if row["scopes"] else None
            return self.create(
                row["owner_id"],
                name=row["name"],
                scopes=scopes,
                expires_at=row["expires_at"],
            )

    def list(self, owner_id: str) -> list[dict]:
        with self._infra._orchestrator.command():
            rows = self._infra._store.execute(
                "SELECT * FROM api_keys WHERE owner_id = ? AND revoked = 0 ORDER BY created_at",
                (owner_id,),
            ).fetchall()
            return [self._row_to_dict(dict(row)) for row in rows]

    def get(self, key_id: str) -> dict | None:
        with self._infra._orchestrator.command():
            row = self._infra._store.execute(
                "SELECT * FROM api_keys WHERE id = ?", (key_id,)
            ).fetchone()
            if row is None:
                return None
            return self._row_to_dict(dict(row))

    def flush(self) -> int:
        return 0

    def dirty_count(self) -> int:
        return 0

    def _row_to_dict(self, row: dict) -> dict:
        scopes = json.loads(row["scopes"]) if row.get("scopes") else None
        return {
            "id": row["id"],
            "owner_id": row["owner_id"],
            "name": row["name"],
            "scopes": scopes,
            "last_used_at": row["last_used_at"],
            "expires_at": row["expires_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
