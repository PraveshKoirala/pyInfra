#!/usr/bin/env python3
"""pyInfra benchmark suite — run with: python benchmarks/bench.py"""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))

import statistics, tempfile, time, threading, random
from pyInfra import Infra

def bench(name, fn, *, n=10_000, warmup=1_000):
    for _ in range(warmup):
        try: fn()
        except: pass
    latencies = []
    t0 = time.perf_counter()
    for _ in range(n):
        s = time.perf_counter()
        try: fn()
        except: pass
        latencies.append(time.perf_counter() - s)
    total = time.perf_counter() - t0
    ops = n / total
    p99 = statistics.quantiles(latencies, n=100)[98] * 1_000_000
    print(f"  {name:<50} {ops:>10,.0f} ops/sec   p99={p99:>7.1f}µs")

print("=" * 80)
print("pyInfra Benchmark Suite")
print("=" * 80)

# KV
print("\n[KV Domain]")
with tempfile.TemporaryDirectory() as d:
    infra = Infra(f"{d}/b.db")
    bench("kv.set EVENTUAL", lambda: infra.kv.set("ns","k","v"))
    bench("kv.get hot cache", lambda: infra.kv.get("ns","k"))
    bench("kv.set STRICT (WAL)", lambda: infra.kv.set("ns","k","v",durability="strict"), n=2000, warmup=200)
    bench("kv.incr atomic", lambda: infra.kv.incr("ns","ctr"))
    infra.close()

# Jobs
print("\n[Jobs Domain]")
with tempfile.TemporaryDirectory() as d:
    infra = Infra(f"{d}/b.db")
    bench("jobs.enqueue EVENTUAL", lambda: infra.jobs.enqueue("q","t",{"x":1}), n=5000, warmup=500)
    infra.close()

# Strict tx
print("\n[Strict Transaction]")
with tempfile.TemporaryDirectory() as d:
    infra = Infra(f"{d}/b.db")
    def strict_tx():
        with infra.strict():
            infra.kv.set("ns","a",1)
            infra.kv.set("ns","b",2)
            infra.kv.set("ns","c",3)
    bench("strict() 3-write tx", strict_tx, n=1000, warmup=100)
    infra.close()

# Rate limits
print("\n[Rate Limits]")
with tempfile.TemporaryDirectory() as d:
    infra = Infra(f"{d}/b.db")
    bench("rate_limits.check_sliding()", lambda: infra.rate_limits.check_sliding("ns","k",limit=99999,window=60_000))
    bench("rate_limits.check() fixed-window", lambda: infra.rate_limits.check("ns","k",limit=99999,window=60_000))
    infra.close()

# Feature Flags
print("\n[Feature Flags]")
with tempfile.TemporaryDirectory() as d:
    infra = Infra(f"{d}/b.db")
    infra.flags.enable("feat", rollout=0.5)
    bench("flags.is_enabled() 50% rollout", lambda: infra.flags.is_enabled("feat","user_123"))
    bench("flags.is_enabled() 100%", lambda: infra.flags.is_enabled("feat"))
    infra.close()

# Sessions
print("\n[Sessions]")
with tempfile.TemporaryDirectory() as d:
    infra = Infra(f"{d}/b.db")
    tok = infra.sessions.create("u1")
    bench("sessions.create()", lambda: infra.sessions.create("u"), n=2000, warmup=200)
    bench("sessions.get() hot", lambda: infra.sessions.get(tok))
    infra.close()

# Circuit breaker
print("\n[Circuit Breaker]")
with tempfile.TemporaryDirectory() as d:
    infra = Infra(f"{d}/b.db")
    def cb():
        with infra.circuit.call("svc"):
            pass
    bench("circuit.call() happy path", cb)
    infra.close()

# Counters
print("\n[Counters]")
with tempfile.TemporaryDirectory() as d:
    infra = Infra(f"{d}/b.db")
    bench("counters.incr()", lambda: infra.counters.incr("hits"))
    bench("counters.get()", lambda: infra.counters.get("hits"))
    infra.close()

# Ranks
print("\n[Leaderboard]")
with tempfile.TemporaryDirectory() as d:
    infra = Infra(f"{d}/b.db")
    for i in range(1000):
        infra.ranks.add("game", f"u{i}", random.random()*1000)
    bench("ranks.add() 1k board", lambda: infra.ranks.add("game","ux",500.0))
    bench("ranks.top(10) 1k board", lambda: infra.ranks.top("game",10))
    bench("ranks.rank() lookup", lambda: infra.ranks.rank("game","u500"))
    infra.close()

# App config
print("\n[App Config]")
with tempfile.TemporaryDirectory() as d:
    infra = Infra(f"{d}/b.db")
    infra.appconfig.set("db_url", "postgres://...")
    bench("appconfig.get() hot", lambda: infra.appconfig.get("db_url"))
    bench("appconfig.set() STRICT", lambda: infra.appconfig.set("x","y"), n=2000, warmup=200)
    infra.close()

# Search
print("\n[Search FTS5]")
with tempfile.TemporaryDirectory() as d:
    infra = Infra(f"{d}/b.db")
    for i in range(500):
        infra.search.index("p", f"d{i}", f"blue widget number {i} cheap quality")
    bench("search.index() 500-doc corpus", lambda: infra.search.index("p","dx","new product now"), n=1000, warmup=100)
    bench("search.query() FTS5", lambda: infra.search.query("p","blue widget"), n=1000, warmup=100)
    infra.close()

# Concurrency correctness
print("\n[Concurrency]")
with tempfile.TemporaryDirectory() as d:
    infra = Infra(f"{d}/b.db")
    n_t, n_e = 16, 500
    t0 = time.perf_counter()
    ts = [threading.Thread(target=lambda: [infra.kv.incr("ns","s") for _ in range(n_e)]) for _ in range(n_t)]
    for t in ts: t.start()
    for t in ts: t.join()
    el = time.perf_counter() - t0
    final = infra.kv.get("ns","s")
    ok = "correct" if final == n_t*n_e else f"got {final}"
    print(f"  {'16-thread concurrent incr (' + ok + ')':<50} {(n_t*n_e)/el:>10,.0f} ops/sec")
    infra.close()

# Cold start
print("\n[Cold Start]")
with tempfile.TemporaryDirectory() as d:
    infra = Infra(f"{d}/b.db")
    for i in range(10_000):
        infra.kv.set("ns",f"k{i}",f"v{i}")
    infra.flush()
    infra.close()
    t0 = time.perf_counter()
    i2 = Infra(f"{d}/b.db")
    ms = (time.perf_counter()-t0)*1000
    cnt = len(i2.kv.list("ns"))
    i2.close()
    print(f"  {'Cold start: 10k KV rows':<50} {ms:>10.1f} ms")

print("\n" + "=" * 80)
print("All benchmarks complete.")
