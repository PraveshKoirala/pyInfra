"""Cache domain.

Cache is memory-only. It is for cheap local caching and memoization, not durable
state.
"""

from __future__ import annotations

from functools import wraps
from typing import Any, Callable

from ...clock import now_ms, ttl_to_expires_at
from .records import CacheEntry


class CacheDomain:
    """Memory-only namespaced cache."""

    def __init__(self, infra: Any) -> None:
        self._infra = infra
        self._entries: dict[tuple[str, str], CacheEntry] = {}

    def __getitem__(self, namespace: str) -> Any:
        """Return a dict-style ``CacheNamespace`` view (Tier 1)."""
        from ..._views import CacheNamespace

        return CacheNamespace(self, namespace)

    def __call__(self, *, ttl: float | int | None = None, namespace: str | None = None,
                 key: Callable[..., str] | None = None):
        """Memoize decorator (Tier 3).

        Default namespace is ``f"__memo__:{func.__qualname__}"`` so memoized
        entries never collide with manual ``cache["ns"]`` entries (spec D5).
        """
        def decorator(func):
            ns = namespace if namespace is not None else f"__memo__:{func.__qualname__}"
            return self.memoize(ns, ttl=ttl, key=key)(func)

        return decorator

    def set(self, namespace: str, key: str, value: Any, *, ttl: float | int | None = None) -> None:
        entry_key = self._entry_key(namespace, key)
        entry = CacheEntry(
            namespace=namespace,
            key=key,
            value=value,
            expires_at=ttl_to_expires_at(ttl),
            created_at=now_ms(),
        )
        with self._infra._orchestrator.command():
            self._entries[entry_key] = entry

    def get(self, namespace: str, key: str, default: Any = None) -> Any:
        entry_key = self._entry_key(namespace, key)
        with self._infra._orchestrator.command():
            entry = self._entries.get(entry_key)
            if entry is None:
                return default
            if entry.expired(now_ms()):
                self._entries.pop(entry_key, None)
                return default
            return entry.value

    def delete(self, namespace: str, key: str) -> None:
        with self._infra._orchestrator.command():
            self._entries.pop(self._entry_key(namespace, key), None)

    def clear(self, namespace: str | None = None) -> None:
        with self._infra._orchestrator.command():
            if namespace is None:
                self._entries.clear()
                return
            for entry_key in list(self._entries):
                if entry_key[0] == namespace:
                    self._entries.pop(entry_key, None)

    def memoize(self, namespace: str, *, ttl: float | int | None = None, key: Callable[..., str] | None = None):
        """Cache function return values by arguments."""
        if not namespace:
            raise ValueError("namespace is required.")

        def decorator(func):
            @wraps(func)
            def wrapper(*args, **kwargs):
                cache_key = key(*args, **kwargs) if key is not None else self._memo_key(args, kwargs)
                missing = object()
                cached = self.get(namespace, cache_key, missing)
                if cached is not missing:
                    return cached
                value = func(*args, **kwargs)
                self.set(namespace, cache_key, value, ttl=ttl)
                return value

            return wrapper

        return decorator

    def list(self, namespace: str | None = None) -> list[CacheEntry]:
        with self._infra._orchestrator.command():
            current = now_ms()
            output = []
            for entry_key, entry in list(self._entries.items()):
                if entry.expired(current):
                    self._entries.pop(entry_key, None)
                    continue
                if namespace is not None and entry.namespace != namespace:
                    continue
                output.append(entry)
            return sorted(output, key=lambda entry: (entry.namespace, entry.key))

    def dirty_count(self) -> int:
        return 0

    def flush(self) -> int:
        return 0

    def _entry_key(self, namespace: str, key: str) -> tuple[str, str]:
        if not namespace:
            raise ValueError("namespace is required.")
        if not key:
            raise ValueError("key is required.")
        return namespace, key

    def _memo_key(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> str:
        return repr((args, tuple(sorted(kwargs.items()))))
