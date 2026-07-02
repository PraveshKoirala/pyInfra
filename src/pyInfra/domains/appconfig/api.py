"""App Config domain."""

from __future__ import annotations

import json
from typing import Any, Callable

from ...clock import now_ms
from ...crypto import decrypt, encrypt, is_encrypted
from ...durability import STRICT, normalize_durability


class AppConfigDomain:
    """Application configuration storage with STRICT durability and watch callbacks."""

    default_durability = STRICT

    def __init__(self, infra: Any) -> None:
        self._infra = infra
        self._cache: dict[str, Any] = {}
        self._meta: dict[str, dict] = {}  # key -> {secret, description, created_at, updated_at}
        self._watchers: dict[str, list[Callable]] = {}
        self.load_from_sqlite()

    def __getitem__(self, key: str) -> Any:
        return self.require(key)

    def __setitem__(self, key: str, value: Any) -> None:
        self.set(key, value)

    def __delitem__(self, key: str) -> None:
        self.delete(key)

    def __contains__(self, key: str) -> bool:
        return key in self._cache

    def __iter__(self):
        """Yield ``(key, masked_value)`` pairs so ``dict(appconfig)`` masks secrets.

        ``dict()`` consumes an iterable of key/value pairs here (this object does
        not expose ``keys()``), so secret values surface as ``"***"`` exactly like
        ``.list()``.
        """
        for item in self.list():
            yield (item["key"], item["value"])

    def _provider(self):
        """Return the configured key provider, or None when encryption is off."""
        return getattr(self._infra, "_encryption", None)

    def set(self, key: str, value: Any, *, secret: bool = False,
            description: str | None = None, durability=None) -> None:
        durability = normalize_durability(durability, self.default_durability)
        ts = now_ms()
        existing = self._meta.get(key)
        provider = self._provider()
        payload: bytes | str
        if secret and provider is not None:
            # Store an encrypted envelope at rest (never plaintext).
            payload = encrypt(json.dumps(value).encode("utf-8"), provider)
        else:
            payload = json.dumps(value)
        with self._infra._orchestrator.command():
            self._infra._store.execute(
                """
                INSERT INTO app_config(key, value, serializer, secret, description, created_at, updated_at)
                VALUES(?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value=excluded.value,
                    serializer=excluded.serializer,
                    secret=excluded.secret,
                    description=excluded.description,
                    updated_at=excluded.updated_at
                """,
                (key, payload, "json", 1 if secret else 0,
                 description, existing["created_at"] if existing else ts, ts),
            )
            self._cache[key] = value
            self._meta[key] = {
                "secret": secret,
                "description": description,
                "created_at": existing["created_at"] if existing else ts,
                "updated_at": ts,
            }
            # Fire watchers
            for cb in self._watchers.get(key, []):
                try:
                    cb(value)
                except Exception:
                    pass

    def get(self, key: str, default: Any = None) -> Any:
        return self._cache.get(key, default)

    def require(self, key: str) -> Any:
        if key not in self._cache:
            raise KeyError(f"app_config key not found: {key!r}")
        return self._cache[key]

    def delete(self, key: str, *, durability=None) -> None:
        with self._infra._orchestrator.command():
            self._infra._store.execute("DELETE FROM app_config WHERE key = ?", (key,))
            self._cache.pop(key, None)
            self._meta.pop(key, None)

    def list(self, *, include_secrets: bool = False) -> list[dict]:
        result = []
        for key, meta in self._meta.items():
            display_value: Any
            if meta["secret"] and not include_secrets:
                display_value = "***"
            else:
                display_value = self._cache.get(key)
            result.append({
                "key": key,
                "value": display_value,
                "secret": meta["secret"],
                "description": meta["description"],
                "updated_at": meta["updated_at"],
            })
        return result

    def watch(self, key: str, callback: Callable[[Any], None]) -> None:
        self._watchers.setdefault(key, []).append(callback)

    def snapshot(self) -> dict[str, Any]:
        return {k: v for k, v in self._cache.items() if not self._meta.get(k, {}).get("secret", False)}

    def load_from_sqlite(self) -> None:
        rows = self._infra._store.execute(
            "SELECT key, value, secret, description, created_at, updated_at FROM app_config"
        ).fetchall()
        provider = self._provider()
        for row in rows:
            raw = row["value"]
            # An encrypted secret is stored as a crypto envelope (bytes). Decrypt it
            # when a key provider is configured; a legacy plaintext secret (written
            # with encryption off) is returned as-is and re-encrypted on next write.
            if isinstance(raw, (bytes, bytearray)) and is_encrypted(raw):
                if provider is not None:
                    try:
                        value: Any = json.loads(decrypt(bytes(raw), provider).decode("utf-8"))
                    except Exception:
                        # Cannot decrypt (wrong/missing key for this blob): keep the
                        # raw envelope rather than crash the whole load.
                        value = bytes(raw)
                else:
                    # Encryption not configured but blob is encrypted: cannot read.
                    value = bytes(raw)
            else:
                try:
                    value = json.loads(raw)
                except Exception:
                    value = raw
            self._cache[row["key"]] = value
            self._meta[row["key"]] = {
                "secret": bool(row["secret"]),
                "description": row["description"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
