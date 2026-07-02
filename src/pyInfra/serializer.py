"""JSON serialization used by the MVP persistence layer."""

from __future__ import annotations

import json
from typing import Any

from .errors import SerializationError


class JsonSerializer:
    """Serialize JSON-compatible Python values to UTF-8 bytes."""

    name = "json"

    def dumps(self, value: Any) -> bytes:
        try:
            text = json.dumps(value, sort_keys=True, separators=(",", ":"))
            return text.encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise SerializationError(f"Value is not JSON serializable: {exc}") from exc

    def loads(self, data: bytes | str | None) -> Any:
        if data is None:
            return None
        try:
            if isinstance(data, bytes):
                data = data.decode("utf-8")
            return json.loads(data)
        except (TypeError, ValueError, UnicodeDecodeError) as exc:
            raise SerializationError(f"Value could not be decoded as JSON: {exc}") from exc
