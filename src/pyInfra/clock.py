"""Time helpers.

Internally pyInfra stores UTC Unix timestamps in integer milliseconds.
"""

from __future__ import annotations

import time


def now_ms() -> int:
    """Return current UTC Unix time in milliseconds."""
    return int(time.time() * 1000)


def ttl_to_expires_at(ttl: float | int | None) -> int | None:
    """Convert a TTL in seconds into an absolute millisecond timestamp."""
    if ttl is None:
        return None
    if ttl <= 0:
        return now_ms()
    return now_ms() + int(float(ttl) * 1000)


def duration_to_ms(value: int | float | str) -> int:
    """Convert seconds or a compact duration string into milliseconds."""
    if isinstance(value, str):
        text = value.strip().lower()
        if len(text) < 2:
            raise ValueError("duration string must look like '5s', '10m', '2h', or '1d'.")
        amount = float(text[:-1])
        unit = text[-1]
        factors = {"s": 1000, "m": 60_000, "h": 3_600_000, "d": 86_400_000}
        if unit not in factors:
            raise ValueError("duration unit must be one of: s, m, h, d.")
        millis = int(amount * factors[unit])
    else:
        millis = int(float(value) * 1000)
    if millis < 0:
        raise ValueError("duration must not be negative.")
    return millis
