---
title: "Sidecar: packaging, CI integration, honest benchmarks, soak"
labels: sidecar, release
milestone: Multiprocess sidecar
---
**Read #1, #2; blocked by #4–#9.** Closes the epic: ship it, prove it, measure it
honestly.

## Packaging

- Second distribution from this repo (name per RFC #3, working name `pyinfra-rt-server`),
  containing server + client; core `pyinfra-rt` stays untouched and dependency-free.
- Version pinning per RFC. Wire-protocol version surfaced in both packages and checked
  at handshake (mismatched pair fails loudly with upgrade instructions).

## CI

- New job matrix (both OSes): start a real sidecar subprocess, run the #6 parity suite
  and #7–#10 test sets against it, shut down gracefully, assert zero stderr tracebacks.
- The existing 8 jobs must stay green and unmodified — sidecar failures must not be
  maskable by re-running only sidecar jobs.

## Benchmarks (honesty rules from `benchmarks/PUBLISHABLE_REPORT.md` apply)

- Same-machine measurements: embedded vs wire (TCP; unix socket if shipped) vs direct
  WAL read (#10), for kv get/set, jobs enqueue/claim/complete, one strict batch.
- Publish medians + bands, concurrency sweep including the saturation knee, on the
  standard 4-core reference. **Expectation to verify, not assume: wire ops land
  10–25× embedded latency (~50–100µs).** If results are worse, publish them anyway and
  file the finding — do not tune the benchmark until it flatters.
- A 60-second sustained mixed workload against the sidecar with RSS/WAL growth
  assertions (leak gate, mirroring the embedded soak methodology).

## Rejected shortcuts

- Extrapolating wire numbers from embedded numbers ("just add 50µs") — measure.
- Benchmarking with one client connection only — the story is multiprocess; sweep 1/4/8
  client processes.
- Skipping Windows CI for the server because named pipes/sockets differ — TCP baseline
  runs everywhere; that is why it is the baseline.

## Acceptance criteria

- [ ] `pip install pyinfra-rt-server` → `python -m pyinfra_server` works on both OSes
- [ ] CI green including new sidecar jobs
- [ ] `benchmarks/` report section with real wire numbers + methodology
- [ ] `docs/` deployment guide: embedded vs sidecar decision table, supervision,
      the graduation story
- [ ] Gate stack green; audit entry; epic #2 checklist updated
