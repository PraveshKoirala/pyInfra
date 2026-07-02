"""Rate-limit helper backing ``infra.rate_limit`` (spec Tier 3).

A single object supports two disjoint syntaxes:

- as a decorator: ``@infra.rate_limit(ns, limit=.., window=..)`` — raises
  ``RateLimitExceeded`` when the derived key is over its limit.
- as a context manager: ``with infra.rate_limit(ns, key, limit=.., window=..)
  as allowed:`` — yields the boolean and never raises.

Both route through the same ``rate_limits.check`` / ``check_sliding`` methods.
"""

from __future__ import annotations

from functools import wraps
from types import TracebackType
from typing import Any, Callable, Literal

from .errors import RateLimitExceeded


class RateLimiter:
    def __init__(
        self,
        infra: Any,
        namespace: str,
        key: Any = None,
        *,
        limit: int,
        window: int | float | str,
        sliding: bool = True,
    ) -> None:
        self._infra = infra
        self._namespace = namespace
        self._key = key
        self._limit = limit
        self._window = window
        self._sliding = sliding

    def _check(self, key: str) -> bool:
        domain = self._infra.rate_limits
        if self._sliding:
            return bool(domain.check_sliding(
                self._namespace, key, limit=self._limit, window=self._window))
        return bool(domain.check(
            self._namespace, key, limit=self._limit, window=self._window))

    # -- decorator form -------------------------------------------------
    def __call__(self, func: Callable[..., Any]) -> Callable[..., Any]:
        key_fn = self._key if callable(self._key) else None

        @wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            if key_fn is not None:
                bucket = key_fn(*args, **kwargs)
            elif args:
                bucket = args[0]
            else:
                bucket = "__default__"
            if not self._check(str(bucket)):
                raise RateLimitExceeded(
                    f"rate limit exceeded for {self._namespace}:{bucket}")
            return func(*args, **kwargs)

        return wrapper

    # -- context-manager form ------------------------------------------
    def __enter__(self) -> bool:
        bucket = self._key if self._key is not None else "__default__"
        return self._check(str(bucket))

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> Literal[False]:
        return False
