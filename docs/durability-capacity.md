# Durability and Capacity Benchmarks

pyInfra capacity should be discussed in scenario terms, not only raw ops/sec.
The useful unit is a "customer-day": the amount of infra work one active
customer produces in one day.

These numbers are approximations from a local benchmark run. They are useful for
relative comparisons, release gating, and conservative planning. They are not a
production SLA for unknown hardware, payload sizes, retention settings, or user
code.

## Crash Durability Check

`benchmarks/capacity.py --crash-check` starts child Python processes, writes
state, then exits with `os._exit(0)` to bypass normal `Infra.close()` flushing.

Observed behavior:

- strict jobs survive abrupt process exit
- strict outbox items survive abrupt process exit
- strict audit records survive abrupt process exit
- strict event-log records survive abrupt process exit
- unflushed eventual KV does not survive abrupt process exit
- flushed eventual KV survives abrupt process exit
- uncommitted strict transactions roll back
- claimed jobs and outbox items requeue after recovery
- background flushing can make eventual writes survive before abrupt exit
- recovered DB verifies as `ok`

This matches the durability model: strict writes are committed before memory is
published; eventual writes need `flush()` or background flushing.

## Adversarial Checks

`benchmarks/adversarial.py` validates safety rails:

- huge payloads are rejected by backpressure
- queue depth limits reject new jobs
- outbox pending limits reject new outbox items
- conflicting idempotency fingerprints raise
- scheduler catch-up storms are explicit and countable
- import conflicts fail in `insert` mode
- corrupt JSONL imports fail

## Soak Tests

`benchmarks/soak.py` runs a timed workload with:

- background flush/recover/scheduler loops
- job workers
- outbox workers
- configured retention
- periodic backup/checkpoint
- final recovery/verify

Example:

```powershell
python benchmarks\soak.py --seconds 60 --rate 200 --report .bench\soak.json
```

Use short soak tests for regression checks and long soak tests for release
confidence.

## Scenario Definitions

`simple_b2b`

- Light B2B SaaS.
- Per customer-day: profile KV update, event-log append, metric increment, rate-limit check, occasional job, occasional audit.
- Approximate modeled ops/customer: 4.

`workflow_saas`

- Workflow-heavy SaaS.
- Per customer-day: idempotency reserve/complete, three events, two jobs, one outbox item, audit, metric.
- Approximate modeled ops/customer: 11.

`ops_heavy`

- Usage/event-heavy SaaS.
- Per customer-day: usage KV, ten events, ten metrics, ten rate-limit checks, three jobs, two outbox items, audit.
- Approximate modeled ops/customer: 30.

## Latest Local Run

Command:

```powershell
$env:PYTHONPATH = "C:\Users\prave\Documents\infratest\src"
python benchmarks\capacity.py --scenario all --customers 20000
```

Useful report-producing commands:

```powershell
python benchmarks\capacity.py --scenario all --customers 20000 --crash-check --report .bench\capacity.json
python benchmarks\adversarial.py --report .bench\adversarial.json
python benchmarks\soak.py --seconds 600 --rate 200 --report .bench\soak.json
```

Results:

| Scenario | Customer-days | Approx ops | Workload | Flush | Recovery | Customer-days/sec | Conservative/day @20% | Storage/customer-day |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| simple_b2b | 20,000 | 80,000 | 1.061s | 0.495s | 0.382s | 12,854 | 222,115,063 | 424 B |
| workflow_saas | 20,000 | 220,000 | 23.750s | 0.833s | 1.536s | 814 | 14,058,123 | 1,618 B |
| ops_heavy | 20,000 | 600,000 | 40.451s | 4.228s | 3.197s | 448 | 7,735,147 | 3,568 B |

The "Conservative/day @20%" column assumes only 20% of measured single-node
throughput is available for this infra workload over a day. This is still only a
rough capacity envelope. Real applications need additional headroom for HTTP
traffic, user code, SQLite file growth, backups, deploys, OS jitter, and
operator comfort.

## Reading The Numbers

For 200,000 active customer-days/day:

- `simple_b2b` is comfortably inside the measured envelope.
- `workflow_saas` is comfortably inside the measured envelope, but strict jobs
  and outbox dominate runtime.
- `ops_heavy` is still inside the measured envelope on this machine, but storage
  and recovery time become the more important planning constraints.

Approximate storage growth at 200,000 customer-days/day:

- `simple_b2b`: about 85 MB/day
- `workflow_saas`: about 324 MB/day
- `ops_heavy`: about 714 MB/day

That makes retention policy mandatory for event-heavy or workflow-heavy SaaS
apps. Without pruning, storage becomes the limiting factor before raw throughput.

## Practical Guidance

Treat these as planning bands:

- 200k light B2B customer-days/day: reasonable for single-node pyInfra with
  retention, backups, and monitoring.
- 200k workflow-heavy customer-days/day: plausible, but watch strict job/outbox
  volume, recovery time, and database growth.
- 200k ops-heavy customer-days/day: possible in benchmark terms, but should be
  considered near the point where external queues/event storage may become
  operationally attractive.

Graduation signals:

- recovery time exceeds your deploy/restart tolerance
- WAL or DB size routinely hits configured limits
- job/outbox dead-letter volume needs dedicated tooling
- backup windows become too long
- one process cannot reserve enough CPU for application logic plus infra work
- retention requirements conflict with audit/event history needs
