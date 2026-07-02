"""Session Store domain."""

from __future__ import annotations

import json
import secrets
from typing import Any

from ...clock import now_ms
from ...durability import STRICT


class SessionsDomain:
    """Session storage backed directly by SQLite (STRICT durability)."""

    default_durability = STRICT

    def __init__(self, infra: Any) -> None:
        self._infra = infra

    def create(self, user_id: str, *, ttl: float = 3600.0, data: dict | None = None) -> str:
        token = secrets.token_urlsafe(32)
        ts = now_ms()
        expires_at = ts + int(ttl * 1000)
        data_blob = json.dumps(data) if data is not None else None
        with self._infra._orchestrator.command():
            self._infra._store.execute(
                """
                INSERT INTO sessions(token, user_id, data, serializer, created_at, expires_at)
                VALUES(?, ?, ?, ?, ?, ?)
                """,
                (token, user_id, data_blob, "json", ts, expires_at),
            )
        return token

    def get(self, token: str) -> dict | None:
        ts = now_ms()
        with self._infra._orchestrator.command():
            row = self._infra._store.execute(
                "SELECT token, user_id, data, created_at, expires_at FROM sessions WHERE token = ? AND expires_at > ?",
                (token, ts),
            ).fetchone()
        if row is None:
            return None
        data = None
        if row["data"] is not None:
            try:
                data = json.loads(row["data"])
            except Exception:
                data = None
        return {
            "token": row["token"],
            "user_id": row["user_id"],
            "data": data,
            "created_at": row["created_at"],
            "expires_at": row["expires_at"],
        }

    def refresh(self, token: str, *, ttl: float = 3600.0) -> bool:
        ts = now_ms()
        new_expires = ts + int(ttl * 1000)
        with self._infra._orchestrator.command():
            row = self._infra._store.execute(
                "SELECT token FROM sessions WHERE token = ? AND expires_at > ?", (token, ts)
            ).fetchone()
            if row is None:
                return False
            self._infra._store.execute(
                "UPDATE sessions SET expires_at = ? WHERE token = ?", (new_expires, token)
            )
        return True

    def delete(self, token: str) -> bool:
        with self._infra._orchestrator.command():
            row = self._infra._store.execute(
                "SELECT token FROM sessions WHERE token = ?", (token,)
            ).fetchone()
            if row is None:
                return False
            self._infra._store.execute("DELETE FROM sessions WHERE token = ?", (token,))
        return True

    def delete_user(self, user_id: str) -> int:
        with self._infra._orchestrator.command():
            rows = self._infra._store.execute(
                "SELECT token FROM sessions WHERE user_id = ?", (user_id,)
            ).fetchall()
            count = len(rows)
            self._infra._store.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        return count

    def count_active(self) -> int:
        ts = now_ms()
        with self._infra._orchestrator.command():
            row = self._infra._store.execute(
                "SELECT COUNT(*) as cnt FROM sessions WHERE expires_at > ?", (ts,)
            ).fetchone()
        return row["cnt"] if row else 0
