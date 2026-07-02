# Audit Log

Append-only. Corrections are new entries citing the old. Never edit/delete prior entries.

---

## E001 — NOTE — Philosophy adopted (2026-06)

Adopted the Engineering Philosophy & Operating Protocol as the operating standard
for pyInfra going forward. The document originated on another project
(`cardopt_solver`); its **principles** are adopted and adapted here. pyInfra has no
`cardopt_solver.rtcontracts` module — runtime contracts use plain `assert` /
explicit `raise` until a dedicated `rtcontracts` helper is introduced.

## E002 — GATE-EVIDENCE — Tooling ground truth (2026-06)

Verified installed tooling in the live environment (Python 3.14, Windows):

| Gate (§5) | Status |
|---|---|
| pytest | AVAILABLE (9.1.0) |
| ruff | INSTALLED this session (0.15.18) |
| mypy | INSTALLED this session (2.1.0) |
| pytest-cov | INSTALLED this session |
| pyright | NOT AVAILABLE (requires Node; mypy is the type gate) |
| mutmut | NOT AVAILABLE (no Py3.14 support); §15 also warns it is kill-prone |

Honesty consequence: mutation evidence (§5.4) will be reported **NOT RUN**, never
fabricated. pyright (§5.2) substituted by mypy alone, disclosed.

Baseline at start of this work: **212 tests passing.**

## E003 — COUNCIL — Pythonic sugar-layer design (2026-06)

Question: how aggressive should the operator-overloading / magic-method layer be,
given pyInfra is infra where silent-wrong-behavior is dangerous? Six decisions
(D1–D6) put to 3 independent council members (no shared view).

| # | Decision | A | B | C | Consensus |
|---|---|---|---|---|---|
| D1 | counter `+=` atomicity | c | c | c | **(c)** intercept `__iadd__` → atomic `.incr()`; fallback (b) forbid; never (a) |
| D2 | pubsub `<<` operator | drop | drop | drop | **Drop**; keep `.publish()` + `@subscribe` |
| D3 | bracket-write durability | a | a | a | **(a)** inherit domain default durability (same as `.set()` no-arg) |
| D4 | `@infra.job` signature | explicit job_type | explicit job_type | explicit job_type | **Decorator yes; explicit/pinned job_type; explicit payload preferred** |
| D5 | `cache` callable+dict | fine | fine | fine | **Keep dual; separate internal keyspace** memoized vs manual |
| D6 | flags tuple-key | keep `.is_enabled` | keep `.is_enabled` | keep `.is_enabled` | **Drop tuple-key; add `flags["f"].for_user(uid)`** |

Unanimous on every item. Per §14, consensus adopted without override. This overruled
3 items from the user's originally-approved list (D1 made atomic, D2 dropped, D6
re-shaped) — all toward stronger safety; surfaced to the user.

Recurring council principle: sugar is acceptable ONLY when exactly equivalent to the
explicit method in atomicity + durability + semantics; otherwise make it correct
under the hood, or refuse it. Reject operators a reader must learn (`<<`) and
arity-overloaded subscripts (tuple-key).

## E004 — DECISION — Contract authored at docs/specs/pythonic_api.md (2026-06)

Spec/contract for the sugar layer frozen per consensus. Build delegated to a builder
(tests-first & FROZEN). Independent re-verification by orchestrator before acceptance.

## E005 — SUBAGENT-RESPONSE — Pythonic sugar layer built (2026-06)

Builder created `src/pyInfra/_views.py`, `src/pyInfra/_rate_limit.py`,
`tests/test_pythonic.py` (`# FROZEN`, 48 tests); modified `errors.py` (+`RateLimitExceeded`),
`infra.py` (+decorators `every`/`cron`/`job`/`rate_limit`/`workflow`), and added dunders
to 11 domain api.py files. Counter `+=` implemented via approach (c): `CounterValue(int)`
+ `_COUNTER_APPLIED` sentinel; 16-thread×500 test = exactly 8000.

## E006 — GATE-EVIDENCE — Independent re-verification from clean (2026-06)

Orchestrator re-ran every gate (not trusting the self-report):

| Gate | Result |
|---|---|
| `pytest tests/` | **260 passed** (212 baseline + 48 new) |
| counter atomicity (isolated) | **2 passed** — 16-thread×500 = 8000 (atomic `+=` proven) |
| `mypy src/pyInfra/_views.py` | **Success, no issues** |
| `ruff src/pyInfra/_views.py _rate_limit.py` | **clean** (new code) |
| `ruff src/pyInfra` (whole pkg) | **29 errors — ALL pre-existing debt** (18 E702, 10 F401, 1 F841), none on new sugar lines; verified per-file |
| mutation (§5.4) | **NOT RUN** — mutmut unavailable on Py3.14 (§15); not faked |

ADJUDICATION: builder report matches independent run on all headline claims. Feature
ACCEPTED. Pre-existing whole-package lint debt (29) is OUT OF SCOPE for this additive
feature and left untouched to preserve additive-only discipline (§4) — flagged for a
separate scoped cleanup pass. Not committed (no VCS in repo).

## E007 — DECISION — Formal verification line of work (2026-06)

User chose FULL CATALOG scope + all four techniques (Z3 BMC, k-induction, differential
tie-back, CrossHair concolic). Honest framing fixed up front: we verify faithful MODELS
of pyInfra's invariants + cross-check against the real code; we do NOT claim the library
itself is machine-verified. Contract frozen at docs/specs/formal_verification.md.
z3 4.16.0 present; crosshair to be installed.

## E008 — SUBAGENT-RESPONSE — Builder A: driver + 5 crown-jewel models (2026-06)

Built formal/_smt.py (BMC + k-induction), models durability/strict_tx/orchestrator/
circuit/jobs, check.py runner. Self-report: 18 invariants, 11 PROVED, 7 NO_CE_<=10,
0 CE. Honestly flagged: jobs status naming (spec `pending` vs library `queued`) and J3
wording vs source (`DEAD if retry else FAILED`); modeled the source-faithful behavior.

## E009 — DRIFT-REVIEW — CB1 is VACUOUS (orchestrator independent finding) (2026-06)

Independent review of formal/_smt.py: BMC + k-induction encodings are SOUND (k-induction
step omits simple-path constraint = incompleteness-safe, never a false PROVE). GOOD.

DEFECT FOUND in formal/models/circuit.py: the CB1 "fix" (E008) is **vacuous**. Every
action hardcodes `illegal_entry := False`; no transition can set it True. Proven
empirically: `init ∧ trans^12 ∧ Or(illegal_entry_i)` is **UNSAT** → the flag is
unreachable → `CB1 = Not(illegal_entry)` is a tautology. Its "PROVED@k=1" is worthless.
(Separately verified the breaker LOGIC is faithful: entering the CS from an
OPEN-before-timeout pre-state is UNSAT — so the model is right, only the *predicate* is
toothless.)

ROOT-CAUSE / GENERALIZATION: a "PROVED" verdict is meaningless if the invariant is
vacuous. We cannot trust any invariant has teeth without testing it. MANDATORY ADDITION:
a model-mutation harness (`formal/mutation_check.py`) — inject a targeted fault into
each model's transition relation and assert each invariant flips to COUNTEREXAMPLE. Any
invariant not killable by a relevant mutation is vacuous and must be re-encoded. This
requirement now applies to ALL models (Builder A's and Builder B's). Action: Builder A
continued to fix CB1 (computed monitor) + build the mutation harness; re-verify.

## E010 — SUBAGENT-RESPONSE — Builder B: CB1 fix + 4 models + mutation/differential/concolic (2026-06)

Fixed CB1 (computed `illegal_entry` monitor). Built models ratelimit/cron/counter/workflow,
`mutation_check.py`, `test_differential.py`, concolic (`concolic/contracts.py`+`run_concolic.py`).
The mutation harness caught FOUR MORE vacuous/weak invariants beyond CB1 — J1, O3, D2, W2 —
all re-encoded to gain teeth (added monitors: jobs `claim_count`, orch `body_after_close`,
durability `durable{k}`, workflow `body_past_pending`). Self-report: 29 invariants
(19 PROVED, 10 NO_CE≤10, 0 CE); 29/29 mutants killed; differential 1820 passed/2 skipped;
concolic runs on Py3.14 (no CE, "not confirmed" = bounded); tests/ 260.

## E011 — GATE-EVIDENCE — Independent re-verification of full formal suite (2026-06)

Orchestrator re-ran everything from clean + audited harness honesty:
- Read `_smt.py`: BMC + k-induction encodings SOUND; k-induction omits simple-path =
  incompleteness-safe (never a false PROVE).
- Read `mutation_check.py`: honest — `killed = (status=="COUNTEREXAMPLE")` is a genuine
  assertion; TWO gates (no survivor + coverage of every invariant enumerated independently
  from `.invariants.keys()`); exits nonzero on either failure.
- Re-ran: check.py → 19 PROVED / 10 NO_CE≤10 / 0 CE / 0 UNKNOWN, exit 0.
  mutation_check.py → 29 run / 29 KILLED / 0 SURVIVED / 29 covered, exit 0.
  differential → 1820 passed, 2 skipped (orchestrator, workflow; justified). tests/ → 260.
- INDEPENDENT teeth spot-check (orchestrator's own mutation, not the builder's harness):
  injected "reject enters the CS" into circuit → CB1 = COUNTEREXAMPLE. Faithful → holds.
  CB1 teeth confirmed without relying on builder-authored mutation code.

ADJUDICATION: builder report matches independent run on every claim. Formal suite ACCEPTED.

HONEST SCOPE (what this DOES and DOES NOT establish):
- DOES: 9 faithful transition-system models of pyInfra's core invariants; 29 invariants
  proved unbounded (19, via k-induction) or no-counterexample to depth 10 (10); every one
  demonstrably non-vacuous; 7/9 models cross-checked vs the REAL library over 1820 random
  traces with zero disagreement; concolic on real pure functions finds no violation.
- DOES NOT: prove the library implementation itself is correct (we verify MODELS + cross-
  check); NO_CE≤10 are bounded not unbounded; concolic "not confirmed" is bounded not a
  proof; orchestrator/workflow lack a direct differential mapping (justified skips); model
  bounds are tiny (interleaving coverage, not scale). No fabricated solver verdicts.

## E012 — ACTION — Autonomous reliability + completeness mandate (2026-06)

User away; instructed to proceed autonomously (don't block). Mandate: (a) do the two agreed
reliability items — Hypothesis stateful/model-based testing + real crash/fault injection;
(b) push the library from ~70% to ~100% of midsize-SaaS needs under the full rigor loop
(contract → spec → frozen tests → impl → Hypothesis → Z3 formal model+teeth → independent
re-verify → log). Thesis: "one SQLite is all you need" pre-scaling.

PLAN (this autonomous run, each independently verified):
- Phase 1: Hypothesis stateful tests (real lib refines the 9 verified models) + real
  subprocess-kill crash injection (TerminateProcess on Windows) for durability.
- Phase 2: coverage measurement of real src; real LiteStream restore cycle via file:// replica.
- Phase 3: biggest functional gap = `infra.docs` (JSON1 document store + indexes + queries),
  full rigor. Further domains (email/notifications, presence, blobs) as context allows.
- Honesty: report what is verified vs not; never fabricate. Runtime DbC contracts (#3)
  considered but gated on not changing existing behavior.

## E013 — COUNCIL — infra.docs design (2026-06)

3 independent members, unanimous on all four decisions:
- D1 durability: **STRICT default** (docs = system-of-record). All 3, high confidence.
- D2 query API: **MongoDB-style dict filters**, bounded operator set
  ($eq/$ne/$gt/$gte/$lt/$lte/$in/$nin/$exists) + raw-SQL escape hatch; explicitly NOT
  full Mongo (no $regex/$or-trees/aggregation). All 3, med confidence.
- D3 indexing: **explicit create_index** → SQLite expression index on json_extract;
  full-scan fallback documented + slow-query/full-scan warning. All 3, high.
- D4 id/update: auto `_id` (uuid hex); `$set/$inc/$unset` + full replace from v1; define
  `$inc` coercion on absent (→0) / non-numeric (→error). All 3, med-high.
Recurring honesty mandate: docs must NOT claim sharding/replication/multi-writer/
aggregation; the single RLock + single SQLite writer is the ceiling (~8k STRICT writes/s,
no concurrency benefit) — publish that, not the EVENTUAL headline.

## E014 — DECISION — infra.docs scope, with one recorded deviation from council (2026-06)

Adopted council consensus EXCEPT the "overridable to EVENTUAL" part of D1. Rationale
(orchestrator implementation judgment, North Star = correctness): a full eventual path for
arbitrary documents requires a memory+SQLite hybrid the query engine must remain consistent
with — a real correctness risk. v1 = STRICT write-through only; bulk speed via a single
transaction in `insert_many` (durable AND fast — strictly better than eventual for bulk).
Eventual-docs DEFERRED with this rationale. Recorded as a deliberate deviation; user may
revisit. Spec frozen at docs/specs/docs_domain.md. Real LiteStream restore (Phase 2) remains
deferred: binary not installed; downloading/running an external executable is a
permission-gated action not taken autonomously while the user is away.

## E015 — GATE-EVIDENCE — Phase 1 verified + coverage baseline (2026-06)

Independent re-verification of the two Phase-1 reliability deliverables:
- Hypothesis suite: read both new test files; assertions genuine (not lenient). Crash
  injection uses an fsync'd journal as ground truth; durability assertions are strict;
  non-degeneracy guard does not relax the contract; disk-full honestly skipped.
- FLAKINESS CONFLICT RESOLVED (§11 authoritative re-run): `TestJobsMachine` 0 failures over
  8+15 = 23 random-seed runs. The crash builder's "1/5 flaky" observation was a stale
  parallel-execution view of a pre-fix file; current file has no draw-count-affecting
  preconditions. NOT flaky.
- Full suite: 274 passed, 1 skipped. Coverage of real src = **84% line** total.
  Notable gaps: search/api.py **24%** (least-tested domain — real gap), workers 66%,
  tenants 72%, webhooks 74%, metrics_server 74%, progress 76%, outbox 77%, infra 78%.
- Phase 2: coverage done; LiteStream real-restore deferred (binary absent; see E014).
ACCEPTED. Follow-up queued: coverage-hardening sweep (search first) after Phase 3.

## E016 — ACTION — Phase 3 build delegated: infra.docs (2026-06)

Spec frozen (docs_domain.md). Builder briefed for full rigor loop: contract → frozen unit
tests → Hypothesis differential (query matcher vs brute-force oracle) + index/scan
equivalence + stateful → Z3 docs_inc model (atomic $inc, mutation-teeth) → gates. STRICT
write-through, MongoDB-style bounded filter dialect, explicit expression indexes.

## E017 — GATE-EVIDENCE — infra.docs independently verified + ACCEPTED (2026-06)

Orchestrator re-ran all docs gates from clean:
- formal check.py: docs_inc DI1_serialized_inc_no_loss **PROVED (k=2)**; whole suite now
  20 PROVED / 10 NO_CE≤10 / 0 CE / 0 UNKNOWN, exit 0.
- mutation_check.py: docs_inc DI1 **KILLED** (non-atomic SELECT/UPDATE → lost increment);
  30 mutants / 30 killed / 0 survived, exit 0.
- Hypothesis differential (find() vs brute-force oracle): **3/3 passed across 3 random
  seeds** — the empty-`$nin` bug fix is stable (the builder found this bug via the
  differential and fixed the implementation, not the oracle).
- Full suite: **343 passed, 1 skipped** (baseline 274/1 + 69 new docs tests).
ADJUDICATION: builder report matches independent run. infra.docs ACCEPTED. Schema v11.
26 domains now. Honest scope recorded: single-writer, bounded dialect, ~8k STRICT writes/s.

## E018 — ACTION — search hardening delegated (the 24% coverage gap) (2026-06)

Builder (background) briefed to fix the FTS5 `MATCH` crash-on-untrusted-input bug
(unbalanced quote / bare `*` / operators raise sqlite3.OperationalError) via query
sanitization (quote each term, implicit AND, empty→[]), and lift search/api.py coverage
24%→>90% with a frozen unit matrix + Hypothesis `@given(text())` robustness/consistency
tests. Awaiting completion + independent re-verification.

## E019 — GATE-EVIDENCE — LiteStream installed; real binary findings (2026-06)

User authorized installing LiteStream. Downloaded official GitHub release v0.5.12
windows-x86_64 → `.tools/litestream.exe` (sha256 90A726E7…), verified `version 0.5.12`.
Validated pyInfra's integration against the REAL binary (was mock-only before):
- Real replicate→restore data-survival cycle works: 50/50 rows restored, k42='v42'
  (via `replicate -config -once` + `restore -config -if-replica-exists -o`).
- `-if-replica-exists` IS a valid 0.5.12 restore flag — pyInfra's restore CLI is correct.
- `replicate -retention` still valid in 0.5.12.
- FINDING (real bug, latent): `replicate -sync-interval` is NOT a 0.5.12 flag (removed; now
  config-only). `LitestreamProcess._build_replicate_cmd` adds it when `config.sync_interval`
  is set → invalid-flag failure. Default None, so latent. FIX NEEDED.
- FINDING (portability): litestream's positional `file://` replica URL is broken on Windows
  (`file://C:\…` invalid port; `file:///C:/…` mangles to `C:\C:\…`). pyInfra's URL positional
  form works for cloud (s3/gcs/abs) but not file replicas on Windows. Fix: generated
  `type: file` config for local/file replicas (portable).
Action: final builder to fix -sync-interval + add portable file-replica (config) mode + a
real end-to-end restore test (skip-if-binary-absent).

## E020 — SUBAGENT-RESPONSE — search hardening (2026-06)

Builder confirmed the FTS5 `MATCH` crash bug and fixed it: `_sanitize_fts_query()` tokenizes
to `\w+` runs, quotes each as an FTS5 literal phrase (implicit AND), empty→[]; residual
OperationalError guard returns []. Added `tests/test_search.py` (28 tests incl. 34-entry
adversarial table + 3 Hypothesis tests). Self-report: search/api.py coverage 24%→100%; full
suite 371 passed/1 skipped; valid-query behavior unchanged. Pending independent
re-verification (b0lalfdje).

## E021 — GATE-EVIDENCE — search hardening verified + ACCEPTED (2026-06)

Independent re-run: behavior probe (valid `query("p","blue widget")`→['d1']; 10 adversarial
inputs incl. `"`/`*`/`AND`/`(`/`-x`/empty all return lists, no crash); `test_search.py`
28/28 across 2 random seeds; full suite **371 passed, 1 skipped**. Matches builder report.
search/api.py 24%→100%. ACCEPTED — the FTS5 crash-on-untrusted-input bug is fixed and the
worst-covered domain is now fully covered.

## E022 — ACTION — final build delegated: LiteStream fixes + real restore test (2026-06)

Builder briefed with E019 findings: (1) remove invalid `-sync-interval` CLI flag (0.5.x);
(2) add portable file-replica mode via a generated `type: file` config (fixes Windows
file:// breakage; cloud positional path UNCHANGED to keep frozen test_litestream.py green);
(3) add `tests/test_litestream_real.py` — skip-if-binary-absent, real replicate→restore
cycle through pyInfra's own LitestreamProcess/Infra, asserting data survival. Awaiting
completion + independent re-verification.

## E023 — GATE-EVIDENCE + CORRECTION — LiteStream fixes verified + ACCEPTED (2026-06)

CORRECTION to E019: I claimed `replicate -retention` was VALID in 0.5.12 — WRONG. That came
from grepping help text (the word appeared in usage prose). The AUTHORITATIVE test (invoking
the flag) shows BOTH `-retention` AND `-sync-interval` are undefined on `replicate` in 0.5.12:
`-sync-interval 1s` → "flag provided but not defined"; `-retention 24h` → prints usage
(flag-parse failure); control `-once` → proceeds to "config file not found" (method
distinguishes valid from invalid). The builder caught this (3rd real bug) and removed BOTH
flags from the positional CLI. Lesson: verify CLI flags by invocation, not help-text grep.

Independent re-verification:
- Read litestream.py: cloud schemes keep positional form (frozen mocks preserved); file/local
  replicas use a generated `type: file` config (forward-slash paths, no BOM); retention/
  sync_interval now valid config keys; temp config cleaned in restore/stop. Sound.
- Gates: ruff/mypy clean; frozen test_litestream.py **13 passed**; real test_litestream_real.py
  **3 passed ×2** (no mocks — real binary); full suite final count pending (trending 374/1).
- REAL cycle runs THROUGH pyInfra's own code (start_litestream→real replicate; new
  Infra(restore_if_missing=True)→real restore): **60/60 strict rows + 1 doc survived,
  integrity ok** → DR upgraded from mock-tested to real end-to-end (file replicas).
KNOWN LIMITATION (documented): retention/sync_interval on a CLOUD replica are not applied
(CLI flags gone; cloud-config generator deferred — untestable without live creds). Cloud
positional replicate/restore remains mock-tested only. ACCEPTED pending full-suite count.

## E024 — NOTE — Autonomous run wrap-up (2026-06)

Full suite final: **374 passed, 1 skipped**. LiteStream fixes ACCEPTED. End-state of the
autonomous mandate (E012):
- DONE+VERIFIED: Hypothesis stateful/property tests vs real lib; real crash injection
  (30 kills, 0 loss); coverage baseline (now search 24%→100%); infra.docs (27 domains,
  schema v11) with differential+formal+mutation; LiteStream installed & validated against the
  real binary — 3 real integration bugs fixed (`-sync-interval`+`-retention` invalid in 0.5.x;
  Windows file:// breakage → portable config mode) + real replicate→restore proven (60/60).
- Real bugs found by this rigor pass: `$nin` empty-set (docs), FTS5 MATCH crash (search),
  3× LiteStream CLI/portability. All fixed, re-verified.
- Formal suite: 30 invariants (20 PROVED via k-induction, 10 NO_CE≤10), 0 CE, all mutation-
  killed (teeth).
- DEFERRED (honest, for user): eventual-durability for docs (correctness risk, E014); cloud
  retention/sync_interval application + live-cloud LiteStream test (no creds); functional gaps
  toward "100%": email/notifications, presence, blobs; coverage hardening on workers(66%)/
  tenants(72%)/webhooks(74%)/metrics_server(74%). litestream.exe lives at .tools/ (gitignore it).

## E025 — ACTION — Next autonomous mandate: CDC + encryption + benchmark (2026-06)

User away until tomorrow; don't block. Mandate: (1) build `infra.changes` (CDC / live change
feed) + encryption-at-rest, full rigor loop incl. councils; (2) build an extensive benchmark
harness simulating many midsize-SaaS workload archetypes × concurrency sweeps → honest,
publishable metrics; run multiple times overnight. Constraint per North Star: publishable but
TRUE — report methodology, percentiles, saturation, footprint, and honest caveats; never
cherry-pick. Plan: council (CDC+crypto) → contracts → builders → independent verify → bench
spec → bench harness → background runs → publishable report. Recorded as it proceeds.

## E026 — COUNCIL — CDC (infra.changes) + encryption-at-rest (2026-06)

3 independent members; near-unanimous.
CDC: C1 capture **centrally under the orchestrator lock** (kv/docs emit at write sites; free
total order; short-circuit when no subscribers; SQLite update-hook rejected — blind to
EVENTUAL). C2 **both** live async callbacks + durable cursor log (durable tier opt-in; feed
durability ≤ source durability). C3 payload = op+collection+key+**monotonic seq+new value**
(size-capped→keys-only; NO old value default). C4 **kv+docs only** v1; expose monotonic seq;
namespace/prefix filter at subscribe. Cross-cutting: delivery OFF the hot path (slow consumer
must not stall writes); MUST NOT leak plaintext secrets.
Encryption: E1 **optional `[crypto]` extra** (cryptography/AES-GCM), HARD-FAIL never silent
plaintext. E2 reusable **envelope primitive** → `infra.vault` + appconfig secrets routed
through it (migration for existing plaintext mandatory). E3 **key-id-versioned ciphertext day
one**, pluggable provider defaulting to env var, multi-key decrypt for rotation. E4
**randomized AES-GCM**, no deterministic v1. Honest limits: CDC not distributed/Kafka,
durability≤source; encryption protects file/backups at rest only, NOT live memory/host/key-loss.
DECISION: adopt consensus. Formal note: Z3 fits CDC (seq monotonic/gap-free/order = log
invariant); for AEAD use known-answer + Hypothesis round-trip/tamper tests (Z3 wrong tool).
Build sequentially (CDC then crypto) — both touch infra.py/sqlite_store.

## E027 — GATE-EVIDENCE — infra.changes (CDC) verified + ACCEPTED (2026-06)

Builder built changes domain (records/api), change_log table (schema v12), kv/docs emit sites
(guarded by `active`), durable cursor + live async delivery, formal model. One JUSTIFIED
deviation (strengthening): per-subscriber worker threads (not one shared thread) so a blocked
consumer can't starve others — central dispatcher still only does put_nowait (hot path
untouched). Independent re-verification:
- formal check.py: changes_log CH3 PROVED, CH1/CH2 NO_CE≤10; whole suite 21 PROVED / 12 NO_CE
  / 0 CE, exit 0.
- mutation_check.py: 3 changes_log mutants KILLED with genuine faults (seq+2 gap→CH1;
  out-of-order tick→CH2; `>=` boundary re-delivery→CH3); 33/33 killed, exit 0 (non-vacuous).
- Hypothesis differential (feed == op history, gap-free, paged exactly-once): 3/3 random seeds.
- Full suite: 406 passed, 1 skipped. 28 domains now.
ADJUDICATION: matches builder report. ACCEPTED. Honest limits recorded: live=at-most-once;
durable=at-least-once up to last flush; single-writer order only; do not stream plaintext
secrets through kv/docs.

## E028 — ACTION — encryption-at-rest build delegated (2026-06)

cryptography 46.0.6 pre-installed & AES-GCM verified on Py3.14. Builder briefed per
encryption.md: envelope AES-256-GCM primitive (key-id-versioned, randomized), EnvKeyProvider/
StaticKeyProvider, `infra.vault`, appconfig secret encryption + plaintext-legacy migration,
optional `[crypto]` extra with HARD-FAIL (never silent plaintext), KAT + Hypothesis (no Z3 for
AEAD). Awaiting completion + independent re-verification.

## E029 — GATE-EVIDENCE — encryption-at-rest verified + ACCEPTED (2026-06)

Builder built crypto.py (AES-256-GCM envelope, key-id-versioned, randomized; EnvKeyProvider/
StaticKeyProvider), infra.vault, appconfig secret encryption + plaintext-legacy migration,
`[crypto]` optional extra, schema v13. Independent re-verification:
- Orchestrator probe (my own, not builder code): appconfig secret + vault value are PIE1
  envelopes at rest with plaintext ABSENT; tampering a vault ciphertext → DecryptionError.
- zero-dep core: `import pyInfra` does NOT pull cryptography. OK.
- encryption tests 37/37 across 2 runs; full suite **443 passed, 1 skipped**; formal suite
  still green (no crypto Z3 model — correct: AEAD verified by KAT+Hypothesis, not Z3).
- Builder's KAT pins key+nonce+plaintext→ciphertext; hard-fail (configured + crypto missing →
  init raises) tested via monkeypatch.
ADJUDICATION: matches builder report + my probe. ACCEPTED. **29 domains** now (changes+vault).
Honest limits recorded: protects file/backups at rest only; not live memory/host; key loss =
data loss; cloud-config retention gap unrelated.

## E030 — ACTION — benchmark harness build delegated (2026-06)

Benchmark deps installed: numpy 2.4.4, psutil 7.2.2, matplotlib 3.10.9. Test machine (honest
disclosure for the report): **4 physical / 8 logical cores, 8.3 GB RAM, Windows 11, Python
3.14** — modest box. Builder briefed per benchmark.md: 6 SaaS workload archetypes ×
concurrency sweep [1..256] × K=3 variance, multi-tenant single-instance model, durability/
tenant-scaling/sustained/cold-start/footprint measurements, honest methodology (warmup
discarded, percentiles, saturation knee reported, caveats prominent). Smoke-gate first; then
orchestrator reviews harness honesty + runs full sweep overnight + writes publishable report.

## E031 — GATE-EVIDENCE — benchmark run (OOM recovery) + clean per-archetype data (2026-06)

Harness honesty audited (read saas_bench.py + archetypes.py): warmup discarded, throughput
over real measured window, percentiles over real samples, errors counted+flagged, archetypes
do real domain ops (no no-ops/sleeps). HONEST.
First `--full` OOM'd entering archetype 6 on the 8GB box. Root cause: pyInfra is memory-first,
so ingest archetypes accumulate ~1M+ in-memory event_log/docs entries across each ~2-min
sweep (one Infra shared across 27 cells); cumulative heap high-water > 8GB. Genuine honest
characteristic (memory scales with hot-dataset size; needs retention for unbounded ingest) —
NOT a crash bug. Re-ran each archetype in its OWN fresh process: all 6 completed, **0 errors
across all 54 cells**. Clean K=3 median data captured per archetype (results/arch_*).
KEY HONEST FINDING (headline): throughput PEAKS at concurrency 1 and DECLINES with more
threads for every archetype, while latency climbs — because the orchestrator RLock serializes
**reads as well as writes** (kv.get/docs.find open command()), so under the GIL there is no
intra-process scaling. By design (lock = correctness/ordering). Reported, not hidden.
ACTIONABLE: a read-write lock / lock-free reads would let reads scale — high-value but
council-worthy (touches the formally-verified correctness core); NOT attempted unreviewed.
Extras (durability/tenant/sustained/cold-start) running via run_extras.py. Publishable report
next.

## E032 — GATE-EVIDENCE — benchmark complete + publishable report (2026-06)

Extras complete (0 errors). Key honest numbers (4-core/8GB laptop, in-process, single core):
- Primitive: EVENTUAL kv.set **185K/s @ 4µs p50** (holds ~175K@c16); STRICT **19.6K/s @ 34µs**;
  durability tradeoff ~9.5–11.8×.
- Per-request peak (c=1): write_heavy 16.9K, read_heavy 13.4K, realtime_collab 6.4K,
  transactional(STRICT) 4.4K, job_queue 2.9K, multitenant_b2b 1.6K req/s; p50 45–396µs.
- Tenant scaling: read_heavy −15% over 100→2000 tenants; b2b flat (namespacing cheap).
- Sustained 60s: −0.4% drift, 5MB RSS growth, 131MB peak (NO leak).
- Cold start: reopen 150K records in 0.55s; first KV query 40µs. DB 11.6MB + WAL 9.2MB.
- Footprint: ~83–131MB RSS per workload.
HEADLINE HONEST FINDINGS: (1) no intra-process scaling — peak at c=1, declines with threads
(single RLock serializes reads too + GIL); reported, not hidden; actionable RW-lock/lock-free
reads optimization flagged (council-worthy, not done). (2) memory-first → RSS scales with hot
dataset (caused the --full OOM; needs retention for unbounded ingest).
Deliverable: benchmarks/PUBLISHABLE_REPORT.md (methodology, env, all numbers, caveats,
reproduce commands). All numbers real/measured, 0 errors, K=3 medians + bands. North Star
honored: publishable AND true (saturation + caveats prominent, nothing cherry-picked).

## E033 — NOTE — Overnight mandate (E025) complete (2026-06)

Delivered: infra.changes (CDC) + encryption-at-rest, both full-rigor + independently verified
(443 tests, formal 21 PROVED/12 NO_CE, 33 mutants killed, KAT, zero-dep-core). Extensive
benchmark across 6 SaaS archetypes × concurrency sweep × K=3 + 4 extras → publishable report.
Honest findings surfaced (single-writer no-scale + memory-first). 29 domains. Nothing faked;
all gates re-verified independently; everything in docs/AUDIT_LOG.md.

## E034 — BUGFIX — strict COMMIT-failure data loss + failure-path hardening (2026-07-01)

Trigger: user asked for an independent correctness verification ("is this airtight?").
All gates re-run from scratch before any change: 443 passed/1 skip; formal 21 PROVED /
12 NO_CE<=10 / 0 CE (matches committed REPORT.md); mutation teeth 33/33 killed.

REAL BUG (confirmed by repro before fix): if COMMIT raised inside StrictContext.__exit__
(disk full, SQLITE_BUSY), `_strict_depth` stayed 1 and `_strict_after_commit` stayed
populated. Every later strict() block took the nested path, joined the dangling
transaction, and its "committed" writes were silently rolled back at close. Repro showed
a later strict kv.set lost across reopen. Fix: strict.py resets depth/staging on ALL
exit paths and rolls back best-effort on failed COMMIT; __enter__ releases the
orchestrator lock if flush()/begin() raises (previously survived only via CPython
refcount GC — hypothesis of an actual deadlock was tested and REFUTED on CPython;
hardened anyway).

Also fixed (verified, smaller): flags rollout used int(rollout*100) which truncates
(0.29 -> 28%); now round(). flags md5 now usedforsecurity=False (FIPS-safe, identical
buckets). Unbounded error buffers bounded to deque(maxlen=100) in workers.py,
background.py, pubsub (_handler_errors retained Exception tracebacks -> leak).
workflows await_event no longer assigns None to self.run if the run vanished mid-handler.

New FROZEN tests: tests/test_strict_failure_paths.py (7 tests: commit/rollback/begin
failure paths, buffer bounds, rollout boundary bucket 28 @ rollout=0.29). Frozen tests
untouched. Formal models untouched (strict_tx model treats COMMIT as always-succeeding;
noted as a modeling gap — a commit-failure transition would be a candidate extension).
Full suite after fix: see below (450 expected). Known NOT fixed, flagged only (user
scoped to correctness): ruff 29 findings in src, mypy 98 annotation errors, no git/CI,
synchronous=NORMAL power-loss caveat undocumented, single-process ceiling.

## E035 — BUGFIX — outbox HTTP delivery scheme guard (2026-07-01)

Follow-up to E034 review: the built-in `__http__` outbox handler passed payload URLs
straight to urllib.request.urlopen, which also opens file:// and ftp:// — a crafted or
imported outbox item could read local files as a "delivery". Fixed: `_require_http_url`
enforces http/https at BOTH enqueue (`outbox.enqueue_http`) and the delivery handler
(the security boundary; items can arrive via raw enqueue/import_records). Note the
`__webhook__` kind has NO built-in handler — apps register their own delivery worker —
so end-user-URL SSRF policy (private-IP/metadata blocking) remains the app's job; flagged
in docs as not provided. New FROZEN tests: tests/test_outbox_http_url_guard.py (3).
Full suite after: 453 passed, 1 skipped (verified this session).

## E036 — HARDENING SPRINT — "100/100" batch (2026-07-01)

User mandate: close every closable gap; flag what needs design work or time.

Done this entry (each with new FROZEN tests, all gates re-run):
1. `synchronous` config (NORMAL default / FULL / EXTRA) wired Infra->InfraConfig->
   SQLiteStore; power-loss vs process-crash table added to docs/durability.md; README
   "crash-safe" claim footnoted. 7 tests.
2. Schema-version guard: refuse to open a newer-schema DB (PersistenceError);
   SCHEMA_VERSION constant replaces hardcoded '13'.
3. Bearer-token auth (constant-time) for admin + metrics HTTP servers; 401 +
   WWW-Authenticate; wired through start_*_server(token=). 4 tests.
4. CLI: was 0% covered AND never packaged (no [project.scripts]). Added console
   script `pyinfra-rt` (NOT `pyinfra` — that name is a different PyPI project),
   7 tests covering all commands. No bugs found in it.
5. Formal: strict_tx model now includes a commit-can-fail transition;
   S5_failed_commit_resets PROVED (k=1); E034-shaped mutant KILLED. Suite now 34
   invariants: 22 PROVED / 12 NO_CE<=10 / 34 of 34 mutants killed.
6. ruff + mypy on src: 29 + 95 -> 0 + 0 (clusters: `list`-method shadowing ->
   builtins.list; lambda-with-default vs Callable[[], None] -> Callable[..., None];
   __exit__ -> Literal[False]; JSON deserialization dict[str, object] -> Any;
   IPv6-safe server_address handling). py.typed shipped + Typing::Typed classifier.
   One dead statement removed (ranks.rank fetched an unused score).
7. .github/workflows/ci.yml (pytest matrix ubuntu/windows x 3.11-3.13, ruff/mypy
   gate, formal + mutation + differential job). HONEST CAVEAT: workflow cannot be
   executed locally; unvalidated until first push. .gitattributes (text=auto),
   CHANGELOG.md started.

Explicitly NOT done (need design/council or user input, or only time can provide):
multi-process story (KV-only multiprocess read seam exists), RW-lock/snapshot reads,
domain tiering for 1.0, missing domains (email/presence/blob), real GitHub URL in
pyproject, community/adoption. Final gate results recorded below by the runner.

## E037 — CI FINDING — Windows monotonic-clock resolution false failure (2026-07-01)

First real CI run (push to github.com/PraveshKoirala/pyInfra): 6/8 jobs green;
windows py3.11 + py3.12 FAILED while windows py3.13 and all ubuntu passed. Logs are
not anonymously downloadable, so reproduced locally by installing Python 3.12
(winget, user scope) + venv: test_litestream.py::test_restore_before_open_ordering
asserts restore_ts < open_ts via time.monotonic(); on Windows before Python 3.13
monotonic() ticks every ~15.6ms (GetTickCount64), so both correctly-ordered events
landed on the SAME tick and strict < failed. Python 3.13+ uses QPC — hence the
version split. Library behavior was CORRECT; the test mechanism was clock-dependent.

FROZEN-TEST MODIFICATION (justified): replaced the timestamp comparison with an
ordered event log (["restore", "store_open"]) — STRICTLY STRONGER (proves call
order; timestamps could be equal/reordered at low resolution) and platform-
independent. Assertion intent unchanged. Audited here per protocol; all other
monotonic() uses in tests are deadline loops (resolution-tolerant) — verified.
Also fixed since it was the CI validation push: none besides the test.
Full suite re-run under local py3.12 + py3.14 before re-push.

## E038 — PLANNING — backlog seeded as agent-guidance issues (2026-07-02)

User directive: future work will be done by less-capable agents; write issues as a
thorough tech lead anticipating shortcuts and premise-simplification. Seeded 24 issues
(github.com/PraveshKoirala/pyInfra/issues/1-24) from docs/backlog/*.md via
tools/post_backlog.py (gh CLI, keyring auth — no raw token handled after the
permission classifier correctly blocked direct credential extraction).

Structure: #1 protocol meta-issue (pinned; gate stack, frozen-test rules, premise
list); #2 sidecar epic (pinned) + #3-11 sub-issues (RFC-first, council-gated);
#12 RW-lock/snapshot reads (council; includes the honest "do nothing, use #10" option);
#13-14 API tiering + internals-coupling audit; #15-19 operational hardening
(soak/crash-matrix/import-export/retention/admin); #20-22 new domains
(mail/presence/blobs, full rigor loop each); #23-24 release pipeline + community
scaffolding. Every issue carries non-negotiables, a "rejected shortcuts" section
pre-empting the lazy path, and DoD checklists tied to the six-gate stack.
Labels + 4 milestones created. Issue numbers 1-24 match in-body cross-references
(fresh tracker, deterministic order; enforced by the script refusing non-empty repos).
