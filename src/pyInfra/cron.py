"""Minimal 5-field cron expression parser (minute hour dom month dow).

Supports: * | */n | n | n-m | a,b,... for each field.
DOM/DOW semantics: OR when both are restricted (standard Unix cron).
"""
from __future__ import annotations

import calendar
from datetime import datetime, timezone

_RANGES = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 6)]


def _parse_field(text: str, lo: int, hi: int) -> frozenset[int]:
    values: set[int] = set()
    for part in text.split(","):
        part = part.strip()
        if "/" in part:
            base, step_str = part.split("/", 1)
            step = int(step_str)
            if step <= 0:
                raise ValueError(f"cron step must be positive, got {step}")
            if base == "*":
                start, end = lo, hi
            elif "-" in base:
                a, b = base.split("-", 1)
                start, end = int(a), int(b)
            else:
                start = end = int(base)
            values.update(range(start, end + 1, step))
        elif part == "*":
            values.update(range(lo, hi + 1))
        elif "-" in part:
            a, b = part.split("-", 1)
            values.update(range(int(a), int(b) + 1))
        else:
            values.add(int(part))
    bad = [v for v in values if v < lo or v > hi]
    if bad:
        raise ValueError(f"cron value(s) {bad} out of range [{lo}, {hi}]")
    return frozenset(values)


def validate_cron(expr: str) -> None:
    """Raise ValueError if expr is not a valid 5-field cron expression."""
    parts = expr.strip().split()
    if len(parts) != 5:
        raise ValueError(f"cron expression must have 5 fields, got {len(parts)}: {expr!r}")
    for i, (lo, hi) in enumerate(_RANGES):
        _parse_field(parts[i], lo, hi)


def next_cron_ms(expr: str, after_ms: int) -> int:
    """Return the next UTC millisecond timestamp matching expr strictly after after_ms."""
    parts = expr.strip().split()
    if len(parts) != 5:
        raise ValueError(f"cron expression must have 5 fields: {expr!r}")

    minutes = sorted(_parse_field(parts[0], 0, 59))
    hours   = sorted(_parse_field(parts[1], 0, 23))
    doms    = _parse_field(parts[2], 1, 31)
    months  = sorted(_parse_field(parts[3], 1, 12))
    dows    = _parse_field(parts[4], 0, 6)

    dom_star = parts[2] == "*"
    dow_star = parts[4] == "*"

    # Start from the next whole minute
    t = (after_ms // 60_000 + 1) * 60  # seconds
    deadline = t + int(4 * 365.25 * 86400)

    while t < deadline:
        dt = datetime.fromtimestamp(t, tz=timezone.utc)

        if dt.month not in months:
            nm = next((m for m in months if m > dt.month), None)
            if nm is None:
                t = int(datetime(dt.year + 1, months[0], 1, tzinfo=timezone.utc).timestamp())
            else:
                t = int(datetime(dt.year, nm, 1, tzinfo=timezone.utc).timestamp())
            continue

        max_day = calendar.monthrange(dt.year, dt.month)[1]
        cron_dow = (dt.weekday() + 1) % 7  # Python Mon=0 → cron Sun=0

        if not dom_star and not dow_star:
            day_ok = dt.day in doms or cron_dow in dows
        elif not dom_star:
            day_ok = dt.day in doms
        elif not dow_star:
            day_ok = cron_dow in dows
        else:
            day_ok = True

        if not day_ok or dt.day > max_day:
            t = int(datetime(dt.year, dt.month, dt.day, tzinfo=timezone.utc).timestamp()) + 86400
            continue

        if dt.hour not in hours:
            nh = next((h for h in hours if h > dt.hour), None)
            if nh is None:
                t = int(datetime(dt.year, dt.month, dt.day, tzinfo=timezone.utc).timestamp()) + 86400
            else:
                t = int(datetime(dt.year, dt.month, dt.day, nh, 0, tzinfo=timezone.utc).timestamp())
            continue

        if dt.minute not in minutes:
            nm2 = next((m for m in minutes if m > dt.minute), None)
            if nm2 is None:
                nh = next((h for h in hours if h > dt.hour), None)
                if nh is None:
                    t = int(datetime(dt.year, dt.month, dt.day, tzinfo=timezone.utc).timestamp()) + 86400
                else:
                    t = int(datetime(dt.year, dt.month, dt.day, nh, minutes[0], tzinfo=timezone.utc).timestamp())
            else:
                t = int(datetime(dt.year, dt.month, dt.day, dt.hour, nm2, tzinfo=timezone.utc).timestamp())
            continue

        return t * 1000

    raise ValueError(f"No next run found for cron {expr!r} within 4 years")
