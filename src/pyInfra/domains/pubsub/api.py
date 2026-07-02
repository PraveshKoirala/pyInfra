"""PubSub domain.

PubSub is intentionally in-process callback fanout. Durable subscriptions are not
part of the MVP; durable publishes append to the Event Log.
"""

from __future__ import annotations

from collections import defaultdict, deque
from typing import Any, Callable

from ...clock import now_ms
from ...durability import EVENTUAL, MEMORY, STRICT, normalize_durability
from .records import PubSubEvent

Handler = Callable[[PubSubEvent], None]

ERROR_BUFFER_SIZE = 100  # most recent handler errors kept; Exceptions pin tracebacks, so bound it


class PubSubDomain:
    """Exact-topic in-process pub/sub."""

    default_durability = MEMORY

    def __init__(self, infra: Any) -> None:
        self._infra = infra
        self._handlers: dict[str, list[Handler]] = defaultdict(list)
        self._handler_errors: deque[tuple[str, Exception]] = deque(maxlen=ERROR_BUFFER_SIZE)

    def __getitem__(self, topic: str) -> Any:
        """Return a ``TopicView`` usable as a subscribe-decorator and ``.publish``."""
        from ..._views import TopicView

        return TopicView(self, topic)

    def publish(self, topic: str, payload: Any = None, *, durability: str | None = None) -> int:
        """Publish to local subscribers and return handler count.

        `memory` only fans out callbacks. `eventual` and `strict` also append the
        event to `infra.event_log` using the topic as the stream and event type.
        """
        if not topic:
            raise ValueError("topic is required.")
        durability = normalize_durability(durability, self.default_durability)

        if durability in {EVENTUAL, STRICT}:
            self._infra.event_log.append(topic, topic, payload, durability=durability)

        with self._infra._orchestrator.command():
            handlers = list(self._handlers.get(topic, []))

        event = PubSubEvent(topic=topic, payload=payload, created_at=now_ms())
        for handler in handlers:
            try:
                handler(event)
            except Exception as exc:
                self._handler_errors.append((topic, exc))
        return len(handlers)

    def subscribe(self, topic: str, handler: Handler) -> None:
        if not topic:
            raise ValueError("topic is required.")
        with self._infra._orchestrator.command():
            if handler not in self._handlers[topic]:
                self._handlers[topic].append(handler)

    def unsubscribe(self, topic: str, handler: Handler) -> None:
        with self._infra._orchestrator.command():
            handlers = self._handlers.get(topic)
            if not handlers:
                return
            if handler in handlers:
                handlers.remove(handler)
            if not handlers:
                self._handlers.pop(topic, None)

    def list_topics(self) -> list[str]:
        with self._infra._orchestrator.command():
            return sorted(self._handlers.keys())

    def handler_errors(self) -> list[tuple[str, Exception]]:
        return list(self._handler_errors)

    def dirty_count(self) -> int:
        return 0

    def flush(self) -> int:
        return 0

