"""Stats, environment capture, and resource sampling helpers for the SaaS bench.

Everything optional (numpy / psutil) degrades gracefully: percentiles fall back
to a correct nearest-rank manual implementation, RSS/CPU sampling falls back to
best-effort (or zero) without psutil. The report records which path was taken so
the published numbers stay honest about how they were produced.
"""

from __future__ import annotations

import platform
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

try:  # optional
    import numpy as _np
except Exception:  # pragma: no cover - environment dependent
    _np = None

try:  # optional
    import psutil as _psutil
except Exception:  # pragma: no cover - environment dependent
    _psutil = None


HAVE_NUMPY = _np is not None
HAVE_PSUTIL = _psutil is not None


# --------------------------------------------------------------------------- #
# Percentiles
# --------------------------------------------------------------------------- #
def percentiles(samples: list[float], pcts: tuple[float, ...]) -> dict[str, float]:
    """Return {"pXX": value} for each percentile in ``pcts``.

    Uses numpy's linear-interpolation percentile when available, otherwise a
    correct nearest-rank percentile computed manually. Percentiles are always
    computed over the REAL collected samples — never synthesized.
    """
    out: dict[str, float] = {}
    if not samples:
        for p in pcts:
            out[_pct_label(p)] = 0.0
        return out

    if HAVE_NUMPY:
        arr = _np.asarray(samples, dtype="float64")
        for p in pcts:
            out[_pct_label(p)] = float(_np.percentile(arr, p))
        return out

    # Manual nearest-rank percentile (no interpolation): correct and explicit.
    ordered = sorted(samples)
    n = len(ordered)
    for p in pcts:
        if p <= 0:
            out[_pct_label(p)] = float(ordered[0])
            continue
        if p >= 100:
            out[_pct_label(p)] = float(ordered[-1])
            continue
        # nearest-rank: ceil(p/100 * n), 1-indexed
        rank = int(-(-p / 100.0 * n // 1))  # ceil via floor trick
        rank = max(1, min(n, rank))
        out[_pct_label(p)] = float(ordered[rank - 1])
    return out


def _pct_label(p: float) -> str:
    if float(p).is_integer():
        return f"p{int(p)}"
    return f"p{p:g}".replace(".", "_")


def median(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    if n % 2:
        return float(ordered[mid])
    return (ordered[mid - 1] + ordered[mid]) / 2.0


# --------------------------------------------------------------------------- #
# Environment capture
# --------------------------------------------------------------------------- #
def capture_environment(schema_version: str | None = None) -> dict[str, Any]:
    """Capture the host environment for honest hardware disclosure.

    Everything is captured programmatically (never hardcoded). Missing optional
    deps are recorded as such instead of being faked.
    """
    cpu_model = platform.processor() or platform.machine() or "unknown"
    physical_cores: int | None = None
    logical_cores: int | None = None
    total_ram_bytes: int | None = None
    cpu_freq_mhz: float | None = None

    if HAVE_PSUTIL:
        try:
            physical_cores = _psutil.cpu_count(logical=False)
            logical_cores = _psutil.cpu_count(logical=True)
            total_ram_bytes = _psutil.virtual_memory().total
            freq = _psutil.cpu_freq()
            if freq is not None:
                cpu_freq_mhz = float(freq.max or freq.current or 0.0)
        except Exception:
            pass
    if logical_cores is None:
        import os

        logical_cores = os.cpu_count()

    return {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "cpu_model": cpu_model,
        "physical_cores": physical_cores,
        "logical_cores": logical_cores,
        "cpu_freq_mhz": cpu_freq_mhz,
        "total_ram_bytes": total_ram_bytes,
        "total_ram_gib": round(total_ram_bytes / (1024**3), 2) if total_ram_bytes else None,
        "os": platform.system(),
        "os_version": platform.version(),
        "os_release": platform.release(),
        "platform": platform.platform(),
        "python_version": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "sqlite_version": sqlite3.sqlite_version,
        "pyinfra_schema_version": schema_version,
        "gil_enabled": _gil_enabled(),
        "have_numpy": HAVE_NUMPY,
        "have_psutil": HAVE_PSUTIL,
        "numpy_version": getattr(_np, "__version__", None) if HAVE_NUMPY else None,
        "psutil_version": getattr(_psutil, "__version__", None) if HAVE_PSUTIL else None,
        "build_note": "git-less build (no VCS metadata captured)",
    }


def _gil_enabled() -> bool | None:
    """Report GIL status (Python 3.13+ free-threading awareness)."""
    getter = getattr(sys, "_is_gil_enabled", None)
    if callable(getter):
        try:
            return bool(getter())
        except Exception:
            return None
    return True  # standard CPython build: GIL is on


# --------------------------------------------------------------------------- #
# Peak-RSS sampler
# --------------------------------------------------------------------------- #
class PeakRSSSampler:
    """Background sampler for peak process RSS (and a trend series).

    Runs a daemon thread polling psutil at ``interval`` seconds. Without psutil
    it is a no-op that reports 0 and flags itself unavailable so the report can
    say so rather than print a fabricated number.
    """

    def __init__(self, interval: float = 0.1) -> None:
        self.interval = interval
        self.available = HAVE_PSUTIL
        self._proc = _psutil.Process() if HAVE_PSUTIL else None
        self._peak = 0
        self._series: list[tuple[float, int]] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._t0 = 0.0

    def _sample_once(self) -> int:
        if self._proc is None:
            return 0
        try:
            rss = self._proc.memory_info().rss
        except Exception:
            return 0
        if rss > self._peak:
            self._peak = rss
        return rss

    def start(self, record_series: bool = False) -> None:
        if not self.available:
            return
        self._t0 = time.perf_counter()
        self._sample_once()

        def _loop() -> None:
            while not self._stop.is_set():
                rss = self._sample_once()
                if record_series:
                    self._series.append((time.perf_counter() - self._t0, rss))
                self._stop.wait(self.interval)

        self._thread = threading.Thread(target=_loop, name="rss-sampler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if not self.available:
            return
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        self._sample_once()

    @property
    def peak_rss_bytes(self) -> int:
        return self._peak

    @property
    def series(self) -> list[tuple[float, int]]:
        return list(self._series)


def current_rss_bytes() -> int:
    """Best-effort current process RSS (0 if psutil missing)."""
    if not HAVE_PSUTIL:
        return 0
    try:
        return _psutil.Process().memory_info().rss
    except Exception:
        return 0


def process_cpu_times() -> tuple[float, float]:
    """Return (user_seconds, system_seconds) for the current process.

    Falls back to ``time.process_time()`` split into (user, 0) without psutil.
    """
    if HAVE_PSUTIL:
        try:
            t = _psutil.Process().cpu_times()
            return float(t.user), float(t.system)
        except Exception:
            pass
    return float(time.process_time()), 0.0


# --------------------------------------------------------------------------- #
# Result containers
# --------------------------------------------------------------------------- #
@dataclass
class CellResult:
    """One measured cell: archetype x concurrency x single repeat.

    All throughput/latency figures are derived from the REAL measured window
    (warmup excluded) and the REAL collected latency samples.
    """

    archetype: str
    concurrency: int
    repeat: int
    duration_s: float  # actual measured wall window (not requested duration)
    warmup_s: float
    tenants: int
    rng_seed: int

    requests: int
    ops: int
    errors: int

    throughput_rps: float  # requests / measured window
    throughput_ops: float  # ops / measured window

    # latency percentiles in MICROSECONDS, over real per-request samples
    lat_p50_us: float
    lat_p90_us: float
    lat_p99_us: float
    lat_p999_us: float
    lat_max_us: float

    sample_count: int
    error_samples: list[str] = field(default_factory=list)

    @property
    def flagged(self) -> bool:
        """A cell with any errors is FLAGGED — never silently averaged into success."""
        return self.errors > 0

    def to_dict(self) -> dict[str, Any]:
        d = {
            "archetype": self.archetype,
            "concurrency": self.concurrency,
            "repeat": self.repeat,
            "duration_s": self.duration_s,
            "warmup_s": self.warmup_s,
            "tenants": self.tenants,
            "rng_seed": self.rng_seed,
            "requests": self.requests,
            "ops": self.ops,
            "errors": self.errors,
            "flagged": self.flagged,
            "throughput_rps": self.throughput_rps,
            "throughput_ops": self.throughput_ops,
            "lat_p50_us": self.lat_p50_us,
            "lat_p90_us": self.lat_p90_us,
            "lat_p99_us": self.lat_p99_us,
            "lat_p999_us": self.lat_p999_us,
            "lat_max_us": self.lat_max_us,
            "sample_count": self.sample_count,
            "error_samples": self.error_samples[:5],
        }
        return d
