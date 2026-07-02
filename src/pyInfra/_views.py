"""Shared proxy / view classes for the Pythonic sugar layer.

Each class is a thin shell over an existing domain. It adds no new persistence or
SQL: every operation routes through the same public domain method it shadows, so
durability, validation, and locking are identical (spec invariant I1/I2).
"""

from __future__ import annotations

from types import TracebackType
from typing import TYPE_CHECKING, Any, Iterator, Literal

if TYPE_CHECKING:
    from .domains.kv.api import KVDomain
    from .domains.cache.api import CacheDomain
    from .domains.flags.api import FlagsDomain
    from .domains.counters.api import CountersDomain
    from .domains.ranks.api import RanksDomain
    from .domains.locks.api import LocksDomain
    from .domains.locks.records import Lease
    from .domains.circuit.api import CircuitBreakerDomain
    from .domains.progress.api import ProgressDomain
    from .domains.pubsub.api import PubSubDomain


# Module-level sentinel for the atomic counter ``+=`` protocol (spec §counters D1).
class _CounterApplied:
    """Marker returned by ``CounterValue.__iadd__`` so ``__setitem__`` is a no-op."""

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "<_COUNTER_APPLIED>"


_COUNTER_APPLIED = _CounterApplied()


# ---------------------------------------------------------------------------
# kv
# ---------------------------------------------------------------------------
class KVNamespace:
    """Dict-style view over one KV namespace (``infra.kv["ns"]``)."""

    def __init__(self, domain: "KVDomain", namespace: str) -> None:
        self._domain = domain
        self._namespace = namespace

    def __getitem__(self, key: str) -> Any:
        missing: object = object()
        value = self._domain.get(self._namespace, key, missing)
        if value is missing:
            raise KeyError(key)
        return value

    def __setitem__(self, key: str, value: Any) -> None:
        self._domain.set(self._namespace, key, value)

    def __delitem__(self, key: str) -> None:
        if not self._domain.has(self._namespace, key):
            raise KeyError(key)
        self._domain.delete(self._namespace, key)

    def __contains__(self, key: str) -> bool:
        return self._domain.has(self._namespace, key)

    def __iter__(self) -> Iterator[str]:
        return iter(self._domain.list(self._namespace).keys())

    def __len__(self) -> int:
        return len(self._domain.list(self._namespace))

    def keys(self) -> list[str]:
        return list(self._domain.list(self._namespace).keys())

    def get(self, key: str, default: Any = None) -> Any:
        return self._domain.get(self._namespace, key, default)

    def __repr__(self) -> str:
        return f"KVNamespace({self._namespace!r})"


# ---------------------------------------------------------------------------
# cache
# ---------------------------------------------------------------------------
class CacheNamespace:
    """Dict-style view over one cache namespace. A miss returns ``None``."""

    def __init__(self, domain: "CacheDomain", namespace: str) -> None:
        self._domain = domain
        self._namespace = namespace

    def __getitem__(self, key: str) -> Any:
        return self._domain.get(self._namespace, key)

    def __setitem__(self, key: str, value: Any) -> None:
        self._domain.set(self._namespace, key, value)

    def __delitem__(self, key: str) -> None:
        self._domain.delete(self._namespace, key)

    def __contains__(self, key: str) -> bool:
        missing: object = object()
        return self._domain.get(self._namespace, key, missing) is not missing

    def get(self, key: str, default: Any = None) -> Any:
        return self._domain.get(self._namespace, key, default)

    def __repr__(self) -> str:
        return f"CacheNamespace({self._namespace!r})"


# ---------------------------------------------------------------------------
# flags
# ---------------------------------------------------------------------------
class FlagView:
    """Truthiness-aware view over one feature flag."""

    def __init__(self, domain: "FlagsDomain", name: str) -> None:
        self._domain = domain
        self._name = name

    def __bool__(self) -> bool:
        return self._domain.is_enabled(self._name)

    def for_user(self, user_id: str) -> bool:
        return self._domain.is_enabled(self._name, user_id)

    def __repr__(self) -> str:
        return f"FlagView({self._name!r}, enabled={bool(self)})"


# ---------------------------------------------------------------------------
# counters
# ---------------------------------------------------------------------------
class CounterValue(int):
    """An ``int`` snapshot of a counter that supports atomic ``+=`` (spec D1).

    Reading ``infra.counters[name]`` returns one of these. It behaves as a plain
    int for all reads. ``value += n`` performs a single atomic ``domain.incr``.

    Note: capturing ``c = counters[name]`` and then doing ``c += n`` still
    increments the *stored* counter — that is intrinsic to the atomic sugar.
    """

    _domain: "CountersDomain"
    _name: str

    def __new__(cls, domain: "CountersDomain", name: str, value: int) -> "CounterValue":
        obj = super().__new__(cls, value)
        obj._domain = domain
        obj._name = name
        return obj

    def __iadd__(self, amount: int) -> Any:  # type: ignore[override]
        self._domain.incr(self._name, amount)
        return _COUNTER_APPLIED


# ---------------------------------------------------------------------------
# ranks
# ---------------------------------------------------------------------------
class RankBoard:
    """Dict-style view over one leaderboard board."""

    def __init__(self, domain: "RanksDomain", board: str) -> None:
        self._domain = domain
        self._board = board

    def __getitem__(self, member: str) -> float:
        score = self._domain.score(self._board, member)
        if score is None:
            raise KeyError(member)
        return score

    def __setitem__(self, member: str, score: float) -> None:
        self._domain.add(self._board, member, score)

    def __delitem__(self, member: str) -> None:
        if not self._domain.remove(self._board, member):
            raise KeyError(member)

    def __contains__(self, member: str) -> bool:
        return self._domain.score(self._board, member) is not None

    def __len__(self) -> int:
        return self._domain.count(self._board)

    def top(self, n: int = 10, *, ascending: bool = False) -> list[dict[str, Any]]:
        return self._domain.top(self._board, n, ascending=ascending)

    def rank(self, member: str, *, ascending: bool = False) -> int | None:
        return self._domain.rank(self._board, member, ascending=ascending)

    def __repr__(self) -> str:
        return f"RankBoard({self._board!r})"


# ---------------------------------------------------------------------------
# locks
# ---------------------------------------------------------------------------
class LockHandle:
    """Blocking context-manager lock (``with infra.locks["name"]:``)."""

    def __init__(self, domain: "LocksDomain", name: str, *, poll: float = 0.01) -> None:
        self._domain = domain
        self._name = name
        self._poll = poll
        self._lease: "Lease | None" = None

    def __enter__(self) -> "Lease":
        import time

        while True:
            lease = self._domain.acquire(self._name)
            if lease is not None:
                self._lease = lease
                return lease
            time.sleep(self._poll)

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> Literal[False]:
        if self._lease is not None:
            self._domain.release(self._lease.name, self._lease.token)
            self._lease = None
        return False


# ---------------------------------------------------------------------------
# circuit
# ---------------------------------------------------------------------------
class CircuitView:
    """Context-manager + stats view over one circuit breaker."""

    def __init__(self, domain: "CircuitBreakerDomain", name: str) -> None:
        self._domain = domain
        self._name = name
        self._cm: Any = None

    def __enter__(self) -> "CircuitView":
        self._cm = self._domain.call(self._name)
        self._cm.__enter__()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool:
        cm = self._cm
        self._cm = None
        result = cm.__exit__(exc_type, exc, tb)
        return bool(result)

    @property
    def state(self) -> str:
        return self._domain.state(self._name)

    @property
    def failures(self) -> int:
        return int(self._domain.stats(self._name)["failures"])

    def __repr__(self) -> str:
        return f"CircuitView({self._name!r}, state={self.state})"


# ---------------------------------------------------------------------------
# progress
# ---------------------------------------------------------------------------
class ProgressBar:
    """Context-manager progress bar (``with infra.progress(id, total=n) as bar:``)."""

    def __init__(
        self,
        domain: "ProgressDomain",
        task_id: str,
        *,
        total: int | None = None,
        label: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        self._domain = domain
        self._task_id = task_id
        self._total = total
        self._label = label
        self._metadata = metadata

    def __enter__(self) -> "ProgressBar":
        self._domain.start(
            self._task_id,
            self._total,
            label=self._label,
            metadata=self._metadata,
        )
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> Literal[False]:
        if exc_type is None:
            self._domain.complete(self._task_id)
        else:
            self._domain.fail(self._task_id, repr(exc))
        return False

    def __iadd__(self, increment: int) -> "ProgressBar":
        self._domain.update(self._task_id, increment=increment)
        return self

    @property
    def current(self) -> int:
        task = self._domain.get(self._task_id)
        if task is None:
            raise KeyError(self._task_id)
        return int(task["current"])

    @property
    def message(self) -> str | None:
        task = self._domain.get(self._task_id)
        if task is None:
            raise KeyError(self._task_id)
        value = task["message"]
        return None if value is None else str(value)

    @message.setter
    def message(self, value: str) -> None:
        self._domain.update(self._task_id, message=value)

    def __repr__(self) -> str:
        return f"ProgressBar({self._task_id!r})"


# ---------------------------------------------------------------------------
# pubsub
# ---------------------------------------------------------------------------
class TopicView:
    """Subscribe-as-decorator + publish view over one pub/sub topic.

    Deliberately defines no ``__lshift__`` (spec D2).
    """

    def __init__(self, domain: "PubSubDomain", topic: str) -> None:
        self._domain = domain
        self._topic = topic

    def __call__(self, func: Any) -> Any:
        self._domain.subscribe(self._topic, func)
        return func

    def publish(self, payload: Any = None, *, durability: str | None = None) -> int:
        return self._domain.publish(self._topic, payload, durability=durability)

    def __repr__(self) -> str:
        return f"TopicView({self._topic!r})"
