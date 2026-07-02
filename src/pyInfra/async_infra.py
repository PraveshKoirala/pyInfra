"""Async wrapper for Infra.

``AsyncInfra`` wraps every public domain method in ``asyncio.to_thread`` so
callers in async frameworks (FastAPI, aiohttp, async Django) never block the
event loop.  In-process-only primitives (pub_sub subscribe, jobs.worker
decorator registration) are exposed synchronously via ``infra.sync``.

Usage::

    async with AsyncInfra("app.db") as infra:
        await infra.kv.set("settings", "theme", "dark")
        theme = await infra.kv.get("settings", "theme")

    # Register workers/workflows synchronously before starting:
    infra = AsyncInfra("app.db")
    @infra.sync.jobs.worker("emails", "send_welcome")
    def send_welcome(job): ...

    async with infra:
        await infra.jobs.enqueue("emails", "send_welcome", {"user_id": 1})
"""

from __future__ import annotations

import asyncio
from typing import Any

from .infra import Infra


class _AsyncDomainProxy:
    """Wrap all callable attributes of a sync domain in asyncio.to_thread."""

    def __init__(self, domain: Any) -> None:
        self._domain = domain

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._domain, name)
        if not callable(attr):
            return attr

        async def _wrapper(*args: Any, **kwargs: Any) -> Any:
            return await asyncio.to_thread(attr, *args, **kwargs)

        _wrapper.__name__ = name
        return _wrapper


class AsyncInfra:
    """Async-compatible wrapper around Infra.

    All domain method calls are dispatched to a thread pool so the async event
    loop is never blocked by SQLite I/O or the RLock.
    """

    def __init__(self, db_path: str, **kwargs: Any) -> None:
        self._infra = Infra(db_path, **kwargs)

        # Async domain proxies
        self.kv          = _AsyncDomainProxy(self._infra.kv)
        self.jobs        = _AsyncDomainProxy(self._infra.jobs)
        self.outbox      = _AsyncDomainProxy(self._infra.outbox)
        self.idempotency = _AsyncDomainProxy(self._infra.idempotency)
        self.scheduler   = _AsyncDomainProxy(self._infra.scheduler)
        self.workflows   = _AsyncDomainProxy(self._infra.workflows)
        self.event_log   = _AsyncDomainProxy(self._infra.event_log)
        self.pub_sub     = _AsyncDomainProxy(self._infra.pub_sub)
        self.audit       = _AsyncDomainProxy(self._infra.audit)
        self.metrics     = _AsyncDomainProxy(self._infra.metrics)
        self.locks       = _AsyncDomainProxy(self._infra.locks)
        self.rate_limits = _AsyncDomainProxy(self._infra.rate_limits)
        self.cache       = _AsyncDomainProxy(self._infra.cache)
        self.admin       = _AsyncDomainProxy(self._infra.admin)
        self.flags       = _AsyncDomainProxy(self._infra.flags)
        self.sessions    = _AsyncDomainProxy(self._infra.sessions)
        self.circuit     = _AsyncDomainProxy(self._infra.circuit)
        self.counters    = _AsyncDomainProxy(self._infra.counters)
        self.ranks       = _AsyncDomainProxy(self._infra.ranks)
        self.appconfig   = _AsyncDomainProxy(self._infra.appconfig)
        self.search      = _AsyncDomainProxy(self._infra.search)
        self.webhooks    = _AsyncDomainProxy(self._infra.webhooks)
        self.apikeys     = _AsyncDomainProxy(self._infra.apikeys)
        self.progress    = _AsyncDomainProxy(self._infra.progress)
        self.tenants     = _AsyncDomainProxy(self._infra.tenants)
        self.docs        = _AsyncDomainProxy(self._infra.docs)
        self.changes     = _AsyncDomainProxy(self._infra.changes)
        self.vault       = _AsyncDomainProxy(self._infra.vault)

        # Compact aliases
        self.events      = self.event_log
        self.pubsub      = self.pub_sub
        self.ratelimits  = self.rate_limits

    @property
    def sync(self) -> Infra:
        """Return the underlying synchronous Infra instance.

        Use this for registration-only calls (decorators, subscribers) that
        don't do I/O and should not be awaited::

            @infra.sync.jobs.worker("emails", "welcome")
            def send_welcome(job): ...
        """
        return self._infra

    @property
    def config(self):
        return self._infra.config

    async def strict(self):
        raise TypeError(
            "infra.strict() is a synchronous context manager. "
            "Use 'async with asyncio.to_thread(lambda: infra.sync.strict())' "
            "or call infra.sync.strict() directly in a to_thread wrapper."
        )

    async def flush(self, domain: str = "all") -> int:
        return await asyncio.to_thread(self._infra.flush, domain)

    async def flush_status(self) -> dict:
        return await asyncio.to_thread(self._infra.flush_status)

    async def health(self) -> dict:
        return await asyncio.to_thread(self._infra.health)

    async def recover(self) -> dict:
        return await asyncio.to_thread(self._infra.recover)

    async def close(self) -> None:
        await asyncio.to_thread(self._infra.close)

    async def __aenter__(self) -> "AsyncInfra":
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.close()

    # ---- lifecycle passthrough ----

    def start_background(self) -> None:
        self._infra.start_background()

    def stop_background(self, timeout: float = 5.0) -> None:
        self._infra.stop_background(timeout=timeout)

    def start_workers(self, queue: str, **kwargs: Any) -> None:
        self._infra.start_workers(queue, **kwargs)

    def stop_workers(self, timeout: float = 5.0) -> None:
        self._infra.stop_workers(timeout=timeout)

    def start_admin_server(self, **kwargs: Any) -> None:
        self._infra.start_admin_server(**kwargs)

    def stop_admin_server(self, timeout: float = 5.0) -> None:
        self._infra.stop_admin_server(timeout=timeout)

    def start_metrics_server(self, **kwargs: Any) -> None:
        self._infra.start_metrics_server(**kwargs)

    def stop_metrics_server(self, timeout: float = 5.0) -> None:
        self._infra.stop_metrics_server(timeout=timeout)
