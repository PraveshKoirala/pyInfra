# Spec: Formal verification suite (Z3 BMC + k-induction + differential + concolic)

**Status:** FROZEN. Scope per user (E007): FULL CATALOG, all four techniques.

## Honesty contract (non-negotiable, §0)
- We do **NOT** claim "the library is formally verified." We verify **faithful formal
  models** of pyInfra's abstract invariants, cross-check those models against the real
  implementation (differential), and run concolic execution on the real pure functions.
- Every result is reported as exactly one of:
  - `PROVED` — k-induction discharged base + step ⇒ unbounded guarantee.
  - `NO_CE_≤k` — BMC found no counterexample up to depth k (bounded; k reported).
  - `COUNTEREXAMPLE` — a concrete violating trace (must be shown; this is a real bug).
  - `UNKNOWN` — solver returned unknown / timeout (reported honestly, never as proved).
- A fabricated `UNSAT`/`PROVED` is the worst possible outcome. The orchestrator
  re-runs every solver result independently before any acceptance (§11).
- The runner exits nonzero if ANY `COUNTEREXAMPLE` is found — it is a real gate.

## Navigational map
- **Provides:** `formal/` Z3 models, BMC/k-induction driver, differential tests, concolic runner, generated `formal/REPORT.md`.
- **Depends-on:** `z3` (4.16.0, installed), `crosshair` (to be installed), the real
  pyInfra package (differential/concolic only — read-only import, never modified).
- **Consumed-by:** maintainers; the honesty statement in README.

## Directory layout
```
formal/
  _smt.py                  # shared driver: TransitionSystem, bmc(), k_induction()
  models/
    durability.py  strict_tx.py  orchestrator.py  circuit.py  jobs.py
    ratelimit.py   cron.py       counter.py        workflow.py
  check.py                 # runs BMC+k-induction over all models → table + REPORT.md; nonzero on any CE
  test_differential.py     # pytest: same traces through model-semantics vs real library
  concolic/
    contracts.py           # pure-function contracts for crosshair (cron, rate math, bucketing)
  run_concolic.py          # invokes: python -m crosshair check formal/concolic/contracts.py
  REPORT.md                # generated
```

## Shared driver `_smt.py` (exact API — builders code to this)
```python
import z3
from dataclasses import dataclass
from typing import Callable

State = dict[str, z3.ExprRef]            # variable name -> z3 symbol at one step

class TransitionSystem:
    name: str
    def declare(self, step: int) -> State: ...          # fresh vars suffixed _{step}
    def init(self, s: State) -> z3.BoolRef: ...         # initial-state predicate
    def trans(self, s: State, t: State) -> z3.BoolRef:  # transition relation s -> t
    invariants: dict[str, Callable[[State], z3.BoolRef]]  # name -> predicate over a state
    # OPTIONAL executable semantics for differential (same relation, concrete):
    def py_init(self) -> dict: ...                       # concrete initial state
    def py_step(self, state: dict, action: dict) -> dict # concrete transition

@dataclass
class Result:
    invariant: str
    status: str           # "PROVED" | "NO_CE_<=k" | "COUNTEREXAMPLE" | "UNKNOWN"
    k: int
    counterexample: str | None   # printable trace if COUNTEREXAMPLE

def bmc(ts: TransitionSystem, k: int) -> list[Result]:
    # For each invariant inv: SAT-check  init(s0) ∧ ⋀_{i<k} trans(s_i,s_{i+1}) ∧ ⋁_{i<=k} ¬inv(s_i)
    #   UNSAT -> NO_CE_<=k ;  SAT -> COUNTEREXAMPLE (extract model into a readable trace)
    #   unknown -> UNKNOWN

def k_induction(ts: TransitionSystem, k: int) -> list[Result]:
    # base : UNSAT( init(s0) ∧ path(0..k) ∧ ⋁_{i<=k} ¬inv(s_i) )
    # step : UNSAT( path(0..k+1) ∧ ⋀_{i<=k} inv(s_i) ∧ ¬inv(s_{k+1}) )   [simple-path optional]
    # both UNSAT -> PROVED ; base SAT -> COUNTEREXAMPLE ; step SAT only -> NO_CE_<=k ; unknown -> UNKNOWN
```
Counterexample extraction MUST print the per-step values of all state vars so a human
can read the violating trace.

## Invariant catalog (the model semantics must mirror the cited source)

### models/durability.py — crash/recovery (source: kv/api.py durability paths, strict.py)
State: per-key tuples (in_memory_val, sqlite_val, dirty, durability_level), plus a
`flushed` marker and a `crashed` marker. Actions: set(EVENTUAL), set(STRICT), flush, crash, recover.
- D1 `strict_survives_crash`: after crash+recover, every key written STRICT is present in sqlite_val.
- D2 `eventual_lost_iff_unflushed`: after crash+recover, an EVENTUAL key is present iff it was flushed before crash.
- D3 `no_partial_corruption`: recovered sqlite_val for any key is either a fully-written value or the prior committed value — never a torn/partial state.

### models/strict_tx.py — transaction atomicity (source: strict.py)
State: depth, in_tx, staged_writes[], committed[], after_commit_pending[].
Actions: enter, write, raise(exc), exit_ok, enter_nested, exit_nested.
- S1 `all_or_nothing`: after outermost exit, either ALL staged writes are committed (no exc path) or NONE are (exc path).
- S2 `memory_after_commit`: after_commit actions run iff commit happened (never on rollback).
- S3 `nested_no_inner_commit`: a nested exit never commits/rolls back the store; only outermost does.
- S4 `depth_non_negative`: depth ≥ 0 always; returns to 0 after outermost exit.

### models/orchestrator.py — serialization (source: orchestrator.py)
Model N concurrent increments serialized through one mutex on a shared counter.
- O1 `no_lost_update`: after all serialized increments, counter == number of incrs.
- O2 `mutual_exclusion`: never two commands in the critical section simultaneously.
- O3 `closed_blocks`: no command body executes after closed=True.
- O4 `reentrant_ok`: a command entered while already held (same owner) proceeds (no deadlock in model).

### models/circuit.py — breaker FSM (source: circuit/api.py)
State: state∈{CLOSED,OPEN,HALF_OPEN}, failures, opened_at, now. Actions: success, failure, tick.
- CB1 `open_rejects_before_timeout`: if state==OPEN and now-opened_at < recovery_timeout, a call is rejected (cannot enter critical op).
- CB2 `trips_at_threshold`: state becomes OPEN exactly when failures ≥ threshold (from CLOSED/HALF_OPEN).
- CB3 `no_invalid_state`: state always ∈ the three; failures ≥ 0.
- CB4 `half_open_recovers_or_reopens`: from HALF_OPEN, success→CLOSED(failures reset), failure→OPEN.

### models/jobs.py — lifecycle (source: jobs/api.py)
State: per-job status∈{pending,claimed,succeeded,failed,dead}, owner, attempts, max_attempts.
Actions: claim, ack, fail(retry), fail(no-retry), expire_claim.
- J1 `single_owner`: a claimed job has exactly one owner; cannot be claimed by a second worker while claimed.
- J2 `valid_transitions`: only the allowed edges occur; terminal {succeeded,dead} never transition out.
- J3 `attempts_bounded`: attempts ≤ max_attempts; job goes `dead` exactly when a no-retry/over-limit failure occurs.

### models/ratelimit.py — sliding window (source: ratelimits/api.py check_sliding)
Model two adjacent windows + weighted estimate. Actions: tick(advance time), hit.
- R1 `estimate_lower_bounded`: sliding estimate ≥ current-window count.
- R2 `estimate_upper_bounded`: sliding estimate ≤ prev_count + curr_count (the weighting never inflates beyond the two windows).
- R3 `resets_after_window`: after ≥ 2 full windows with no hits, estimate == 0.
- R4 `monotone_within_window`: within a fixed window, each hit strictly increases the estimate.

### models/cron.py — arithmetic (source: cron.py next_cron_ms)
Model a single field-set match over a bounded minute horizon. Actions: none (function-style; encode constraints).
- CR1 `strictly_after`: next_fire(t) > t.
- CR2 `satisfies_fields`: next_fire(t) satisfies all field constraints (minute/hour/dom/month/dow with OR semantics).
- CR3 `is_earliest`: no matching minute strictly between t and next_fire(t).

### models/counter.py — atomic += sentinel (source: counters/api.py + _views.py)
Model the getitem→iadd→setitem sequence under interleaving of two threads.
- CT1 `sentinel_never_stored`: stored value is always an int, never the sentinel.
- CT2 `serialized_no_loss`: when incr is atomic (single critical section), two interleaved `+=` yield +2 (no lost update). Contrast model where get/set are separate (must produce a CE at depth showing loss) — documents WHY the atomic design is needed.

### models/workflow.py — sleep ordinal / resume (source: workflows/api.py)
State: sleep_ordinal, completed_sleeps[], wake_at[]. Actions: execute_to_sleep, resume.
- W1 `ordinal_monotone`: ordinals assigned 1,2,3,... in order on each execution.
- W2 `idempotent_resume`: re-execution skips exactly the sleeps whose wake_at ≤ now; handler body after a not-yet-due sleep never runs twice.

## Differential tie-back (formal/test_differential.py)
For models exposing `py_init`/`py_step` (concrete semantics identical to the symbolic
`trans`), generate seeded random action sequences and assert the concrete model's
observable outcome equals the REAL library's outcome on the same sequence, for:
durability (real Infra crash-sim via close-without-flush), strict_tx (real `infra.strict()`),
circuit (real `infra.circuit`), jobs (real `infra.jobs`), counter (real `infra.counters`),
ratelimit (real `check_sliding`), cron (real `next_cron_ms`). ≥200 seeded sequences each.
This is the bridge that keeps the symbolic models honest.

## Concolic (formal/concolic/contracts.py + run_concolic.py)
Install crosshair (`pip install crosshair-tool`). Write contracted wrappers (pre/post
via asserts) for the REAL functions: `cron.next_cron_ms`, the sliding-window estimate
math, `flags` md5 bucketing determinism (same name+user ⇒ same bucket). Run
`python -m crosshair check` and capture output. Report any counterexample verbatim.

## Gates (exact, run by orchestrator independently)
- `python formal/check.py`              → table; exit 0 (no CE) ; capture full output.
- `python -m pytest formal/test_differential.py -q`  → all pass.
- `python formal/run_concolic.py`        → capture crosshair output verbatim.
- BMC depth: k=10 default per model (k configurable); k-induction attempts k=1..5.
- All prior gates remain green: `python -m pytest tests/ -q` (260).
