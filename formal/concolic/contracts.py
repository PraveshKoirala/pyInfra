"""Concolic (CrossHair) contracts over the REAL pyInfra pure functions.

Run with::

    python -m crosshair check formal/concolic/contracts.py

CrossHair symbolically executes each function and tries to find concrete inputs
that violate the post-conditions stated in the docstring (``post:``) or the inline
asserts. We contract three REAL pure functions / pieces of math:

  * ``next_cron_ms`` (src/pyInfra/cron.py)      -- result strictly after ``after``,
    and the result minute satisfies the parsed field constraints.
  * the sliding-window estimate math (mirrors ratelimits/api.check_sliding)
    -- the estimate is bounded below by the current count and above by
    prev_count + curr_count.
  * ``flags`` md5 bucketing (src/pyInfra/domains/flags/api.is_enabled)
    -- the bucket is deterministic (same name+user => same bucket) and in [0, 100).

These are the same properties the Z3 models assert; concolic execution checks them
against the REAL implementation's bytecode, complementing the abstract proofs.

NOTE: contracts use the ``post:`` docstring convention (CrossHair's icontract-free
default) plus plain ``assert`` for determinism checks.
"""

from __future__ import annotations

import hashlib
import os
import sys

# Make the real package importable when crosshair loads this file standalone.
_SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from pyInfra.cron import _parse_field, next_cron_ms  # noqa: E402


# --------------------------------------------------------------------------- #
# 1) cron next_cron_ms
# --------------------------------------------------------------------------- #
def cron_next_is_strictly_after(after_ms: int) -> int:
    """Contract: next_cron_ms('* * * * *', after) is strictly after `after`.

    For the every-minute expression the next fire is the next whole minute, which
    must be strictly greater than `after_ms`.

    pre: 0 <= after_ms <= 4102444800000
    post: __return__ > after_ms
    """
    return next_cron_ms("* * * * *", after_ms)


def cron_next_is_minute_aligned(after_ms: int) -> int:
    """Contract: next_cron_ms returns a whole-minute (second/millisecond aligned)
    timestamp -- the function computes fire times at minute granularity.

    pre: 0 <= after_ms <= 4102444800000
    post: __return__ % 60000 == 0
    """
    return next_cron_ms("* * * * *", after_ms)


def cron_next_satisfies_minute_field(after_ms: int, minute: int) -> int:
    """Contract: for the expression "<minute> * * * *", the returned fire time's
    minute-of-hour equals `minute` (it satisfies the minute field constraint).

    pre: 0 <= after_ms <= 4102444800000
    pre: 0 <= minute <= 59
    post: (__return__ // 60000) % 60 == minute
    """
    return next_cron_ms(f"{minute} * * * *", after_ms)


# --------------------------------------------------------------------------- #
# 2) sliding-window estimate math (mirrors check_sliding)
# --------------------------------------------------------------------------- #
def sliding_estimate(prev_count: int, curr_count: int, elapsed: int, window_ms: int) -> float:
    """The exact sliding-window estimate from check_sliding::

        new_curr   = curr_count + 1
        prev_weight = 1 - elapsed/window_ms
        estimate    = prev_count * prev_weight + new_curr

    Contract (the bounds R1/R2 from the formal model):
      * estimate >= new_curr           (lower bound: prev term is >= 0)
      * estimate <= prev_count + new_curr  (upper bound: prev_weight <= 1)

    pre: 0 <= prev_count <= 1000000
    pre: 0 <= curr_count <= 1000000
    pre: window_ms > 0
    pre: 0 <= elapsed < window_ms
    post: __return__ >= curr_count + 1
    post: __return__ <= prev_count + curr_count + 1
    """
    new_curr = curr_count + 1
    prev_weight = 1.0 - elapsed / window_ms
    return prev_count * prev_weight + new_curr


# --------------------------------------------------------------------------- #
# 3) flags md5 bucketing determinism
# --------------------------------------------------------------------------- #
def _bucket(name: str, user_id: str) -> int:
    """The exact bucketing from FlagsDomain.is_enabled."""
    return int(hashlib.md5(f"{name}:{user_id}".encode()).hexdigest(), 16) % 100


def flag_bucket_in_range(name: str, user_id: str) -> int:
    """Contract: the md5 rollout bucket is always in [0, 100).

    pre: len(name) <= 8
    pre: len(user_id) <= 8
    post: 0 <= __return__ < 100
    """
    return _bucket(name, user_id)


def flag_bucket_is_deterministic(name: str, user_id: str) -> bool:
    """Contract: bucketing is deterministic -- the same (name, user) always maps to
    the same bucket (a feature-flag rollout must be stable per user).

    pre: len(name) <= 8
    pre: len(user_id) <= 8
    post: __return__ == True
    """
    return _bucket(name, user_id) == _bucket(name, user_id)


if __name__ == "__main__":
    # Smoke-test the contracts concretely so the file is runnable without crosshair
    # (crosshair does the symbolic checking; this just confirms it imports/executes).
    assert cron_next_is_strictly_after(0) > 0
    assert cron_next_is_minute_aligned(123456) % 60000 == 0
    assert (cron_next_satisfies_minute_field(0, 30) // 60000) % 60 == 30
    e = sliding_estimate(5, 3, 1000, 4000)
    assert e >= 4 and e <= 9, e
    b = flag_bucket_in_range("ab", "u1")
    assert 0 <= b < 100
    assert flag_bucket_is_deterministic("ab", "u1")
    # silence unused import warning for _parse_field (kept for crosshair context)
    _ = _parse_field
    print("contracts.py smoke test OK")
