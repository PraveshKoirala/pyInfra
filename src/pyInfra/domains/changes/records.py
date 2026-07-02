"""Record type for the change-data-capture (CDC) feed."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Change:
    """One ordered change event for a kv/docs write.

    ``seq`` is a global, monotonic, gap-free counter (+1 per recorded change),
    assigned by ``ChangesDomain`` while serialized under the orchestrator lock.
    ``value`` carries the NEW value of the write; it is ``None`` for a delete or
    when the serialized value exceeded the size cap (in which case
    ``value_omitted`` is ``True`` and the consumer should re-read the source).
    """

    seq: int            # global monotonic, +1 per recorded change, gap-free
    op: str             # kv: "set"|"delete";  docs: "insert"|"update"|"replace"|"delete"
    domain: str         # "kv" | "docs"
    collection: str     # kv namespace / docs collection
    key: str            # kv key / docs _id
    value: Any | None   # NEW value; None for delete or when omitted
    value_omitted: bool  # True when value exceeded the size cap (consumer re-reads)
    ts: int
