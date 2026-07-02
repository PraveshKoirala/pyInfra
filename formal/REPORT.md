# pyInfra formal verification report

Generated: 2026-07-02 02:44:54Z

Driver: Z3 BMC (depth 10) + k-induction (k=1..5, smallest discharging k reported).

## Status legend

- `PROVED` — k-induction discharged base + step (unbounded guarantee).
- `NO_CE_<=k` — BMC found no counterexample up to depth k (bounded).
- `COUNTEREXAMPLE` — a concrete violating trace (a real finding).
- `UNKNOWN` — solver returned unknown / timeout.

## Results

| model | invariant | status | k |
|-------|-----------|--------|---|
| durability | D1_strict_survives_crash | NO_CE_<=k | 10 |
| durability | D2_eventual_lost_iff_unflushed | NO_CE_<=k | 10 |
| durability | D3_no_partial_corruption | NO_CE_<=k | 10 |
| strict_tx | S1_all_or_nothing | NO_CE_<=k | 10 |
| strict_tx | S2_memory_after_commit | NO_CE_<=k | 10 |
| strict_tx | S3_nested_no_inner_commit | PROVED | 1 |
| strict_tx | S4_depth_non_negative | PROVED | 1 |
| strict_tx | S5_failed_commit_resets | PROVED | 1 |
| orchestrator | O1_no_lost_update | PROVED | 1 |
| orchestrator | O2_mutual_exclusion | NO_CE_<=k | 10 |
| orchestrator | O3_closed_blocks | PROVED | 1 |
| orchestrator | O4_reentrant_ok | PROVED | 1 |
| circuit | CB1_open_rejects_before_timeout | PROVED | 1 |
| circuit | CB2_trips_at_threshold | NO_CE_<=k | 10 |
| circuit | CB3_no_invalid_state | PROVED | 1 |
| circuit | CB4_half_open_recovers_or_reopens | PROVED | 1 |
| jobs | J1_single_owner | PROVED | 1 |
| jobs | J2_valid_transitions | PROVED | 1 |
| jobs | J3_attempts_bounded | PROVED | 1 |
| ratelimit | R1_estimate_lower_bounded | NO_CE_<=k | 10 |
| ratelimit | R2_estimate_upper_bounded | NO_CE_<=k | 10 |
| ratelimit | R3_resets_after_window | PROVED | 1 |
| ratelimit | R4_monotone_within_window | PROVED | 1 |
| cron | CR1_strictly_after | PROVED | 1 |
| cron | CR2_satisfies_fields | PROVED | 1 |
| cron | CR3_is_earliest | PROVED | 1 |
| counter | CT1_sentinel_never_stored | PROVED | 2 |
| counter | CT2_serialized_no_loss | PROVED | 2 |
| workflow | W1_ordinal_monotone | PROVED | 3 |
| workflow | W2_idempotent_resume | NO_CE_<=k | 10 |
| docs_inc | DI1_serialized_inc_no_loss | PROVED | 2 |
| changes_log | CH1_seq_strictly_increasing_gap_free | NO_CE_<=k | 10 |
| changes_log | CH2_recorded_order_eq_commit_order | NO_CE_<=k | 10 |
| changes_log | CH3_cursor_read_exact_after | PROVED | 1 |

## Summary

- PROVED: 22
- NO_CE_<=k: 12
- COUNTEREXAMPLE: 0
- UNKNOWN: 0
