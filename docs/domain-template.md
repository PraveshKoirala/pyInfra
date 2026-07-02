# Domain Template

Use this when adding a new domain. Keep the first version boring and explicit.

## Folder

```text
src/pyInfra/domains/example/
  __init__.py
  api.py
  records.py
```

## records.py

```python
"""Record types used by the Example domain."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ExampleRecord:
    id: str
    payload: Any
    created_at: int
```

Records should be immutable dataclasses. They should contain data only.

## api.py Shape

```python
"""Example domain."""

from __future__ import annotations

from typing import Any

from ...clock import now_ms
from ...durability import EVENTUAL, STRICT, normalize_durability
from ...strict import after_strict_commit, in_strict_transaction
from .records import ExampleRecord


class ExampleDomain:
    default_durability = EVENTUAL

    def __init__(self, infra: Any) -> None:
        self._infra = infra
        self._records: dict[str, ExampleRecord] = {}
        self._dirty_ids: set[str] = set()
        self.load_from_sqlite()

    def create(self, record_id: str, payload: Any, *, durability: str | None = None) -> str:
        default = STRICT if in_strict_transaction(self._infra) else self.default_durability
        durability = normalize_durability(durability, default)
        record = ExampleRecord(id=record_id, payload=payload, created_at=now_ms())

        with self._infra._orchestrator.command():
            if durability == STRICT:
                self._write_record(record)
                if in_strict_transaction(self._infra):
                    after_strict_commit(self._infra, lambda record=record: self._publish_clean(record))
                else:
                    self._publish_clean(record)
                return record.id

            self._records[record.id] = record
            self._dirty_ids.add(record.id)
            return record.id

    def flush(self) -> int:
        with self._infra._orchestrator.command():
            dirty = [self._records[id_] for id_ in self._dirty_ids if id_ in self._records]
            if not dirty:
                return 0
            self._infra._store.begin()
            try:
                for record in dirty:
                    self._write_record(record)
                self._infra._store.commit()
            except Exception:
                self._infra._store.rollback()
                raise
            touched = len(dirty)
            self._dirty_ids.clear()
            return touched

    def load_from_sqlite(self) -> None:
        # Load rows here if the domain persists state.
        pass

    def dirty_count(self) -> int:
        return len(self._dirty_ids)

    def _publish_clean(self, record: ExampleRecord) -> None:
        self._records[record.id] = record
        self._dirty_ids.discard(record.id)

    def _write_record(self, record: ExampleRecord) -> None:
        # Insert or update SQLite row here.
        pass
```

## __init__.py

```python
"""Example domain public exports."""

from .api import ExampleDomain
from .records import ExampleRecord

__all__ = ["ExampleDomain", "ExampleRecord"]
```

## Infra Wiring

In `infra.py`:

1. Import the domain.
2. Instantiate it in `Infra.__init__`.
3. Add it to `flush()` if it can be dirty.
4. Add it to `flush_status()` if it can be dirty.
5. Add health/admin fields only if useful.

## Tests To Add

Minimum tests for a persistent domain:

```text
memory visibility after write
flush persists eventual state
strict write recovers without manual flush
strict block rollback does not leak memory or SQLite state
startup recovery loads rows
invalid input fails before mutation
```

Minimum tests for a memory-only domain:

```text
basic set/get or acquire/release behavior
TTL or expiry behavior if applicable
context manager behavior if applicable
health/admin visibility if exposed
```
