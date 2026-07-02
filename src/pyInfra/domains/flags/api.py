"""Feature Flags domain."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from ...clock import now_ms
from ...durability import EVENTUAL, STRICT, normalize_durability


class FlagsDomain:
    """Feature flag storage with percentage rollout and user targeting."""

    default_durability = EVENTUAL

    def __init__(self, infra: Any) -> None:
        self._infra = infra
        self._flags: dict[str, dict] = {}
        self._dirty_names: set[str] = set()
        self.load_from_sqlite()

    def __getitem__(self, name: str) -> Any:
        from ..._views import FlagView

        if not isinstance(name, str):
            raise TypeError("flag name must be a string; tuple-key access is not supported.")
        return FlagView(self, name)

    def __setitem__(self, name: str, value: bool | float | int) -> None:
        if value is True:
            self.enable(name, rollout=1.0)
        elif value is False:
            self.disable(name)
        elif isinstance(value, (int, float)):
            rollout = float(value)
            if not 0.0 <= rollout <= 1.0:
                raise ValueError("flag rollout must be a float in [0, 1].")
            self.enable(name, rollout=rollout)
        else:
            raise TypeError("flag value must be bool or a float in [0, 1].")

    def __delitem__(self, name: str) -> None:
        self.delete(name)

    def __contains__(self, name: str) -> bool:
        return name in self._flags

    def enable(self, name: str, *, rollout: float = 1.0, targeting: dict | None = None, durability=None) -> None:
        durability = normalize_durability(durability, self.default_durability)
        ts = now_ms()
        existing = self._flags.get(name)
        flag = {
            "name": name,
            "enabled": 1,
            "rollout": rollout,
            "targeting": targeting,
            "created_at": existing["created_at"] if existing else ts,
            "updated_at": ts,
        }
        with self._infra._orchestrator.command():
            if durability == STRICT:
                self._write_flag(flag)
                self._flags[name] = flag
                self._dirty_names.discard(name)
            else:
                self._flags[name] = flag
                self._dirty_names.add(name)

    def disable(self, name: str, *, durability=None) -> None:
        durability = normalize_durability(durability, self.default_durability)
        ts = now_ms()
        existing = self._flags.get(name)
        flag = {
            "name": name,
            "enabled": 0,
            "rollout": 0.0,
            "targeting": existing["targeting"] if existing else None,
            "created_at": existing["created_at"] if existing else ts,
            "updated_at": ts,
        }
        with self._infra._orchestrator.command():
            if durability == STRICT:
                self._write_flag(flag)
                self._flags[name] = flag
                self._dirty_names.discard(name)
            else:
                self._flags[name] = flag
                self._dirty_names.add(name)

    def is_enabled(self, name: str, user_id: str | None = None) -> bool:
        flag = self._flags.get(name)
        if flag is None or not flag["enabled"]:
            return False
        rollout = flag["rollout"]
        if user_id is None:
            return rollout == 1.0
        digest = hashlib.md5(f"{name}:{user_id}".encode(), usedforsecurity=False)
        bucket = int(digest.hexdigest(), 16) % 100
        return bucket < round(rollout * 100)

    def get(self, name: str) -> dict | None:
        return self._flags.get(name)

    def list(self) -> list[dict]:
        return list(self._flags.values())

    def delete(self, name: str, *, durability=None) -> None:
        durability = normalize_durability(durability, self.default_durability)
        with self._infra._orchestrator.command():
            self._flags.pop(name, None)
            self._dirty_names.discard(name)
            self._infra._store.execute("DELETE FROM feature_flags WHERE name = ?", (name,))

    def flush(self) -> int:
        with self._infra._orchestrator.command():
            dirty = [self._flags[n] for n in self._dirty_names if n in self._flags]
            if not dirty:
                return 0
            self._infra._store.begin()
            try:
                for flag in dirty:
                    self._write_flag(flag)
                self._infra._store.commit()
            except Exception:
                self._infra._store.rollback()
                raise
            self._dirty_names.clear()
            return len(dirty)

    def dirty_count(self) -> int:
        return len(self._dirty_names)

    def load_from_sqlite(self) -> None:
        rows = self._infra._store.execute(
            "SELECT name, enabled, rollout, targeting, serializer, created_at, updated_at FROM feature_flags"
        ).fetchall()
        for row in rows:
            targeting = None
            if row["targeting"] is not None:
                try:
                    targeting = json.loads(row["targeting"])
                except Exception:
                    targeting = None
            self._flags[row["name"]] = {
                "name": row["name"],
                "enabled": row["enabled"],
                "rollout": row["rollout"],
                "targeting": targeting,
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }

    def _write_flag(self, flag: dict) -> None:
        targeting_blob = json.dumps(flag["targeting"]) if flag["targeting"] is not None else None
        self._infra._store.execute(
            """
            INSERT INTO feature_flags(name, enabled, rollout, targeting, serializer, created_at, updated_at)
            VALUES(?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                enabled=excluded.enabled,
                rollout=excluded.rollout,
                targeting=excluded.targeting,
                updated_at=excluded.updated_at
            """,
            (flag["name"], flag["enabled"], flag["rollout"], targeting_blob, "json",
             flag["created_at"], flag["updated_at"]),
        )
