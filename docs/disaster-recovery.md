# Disaster Recovery

pyInfra is locally crash-durable for strict writes, but host/disk loss requires
off-node copies.

Recommended tiers:

1. `infra.backup()` to local file, then upload to S3/R2/GCS.
2. Litestream or equivalent SQLite WAL replication to object storage.
3. Volume snapshots plus periodic restore drills.

## Backup Drill

```powershell
$env:PYTHONPATH = "C:\Users\prave\Documents\infratest\src"
pyinfra backup app.db backups\app.db
pyinfra verify backups\app.db
```

For launch evidence, run:

```powershell
python benchmarks\capacity.py --scenario all --customers 20000 --crash-check --report .bench\capacity.json
python benchmarks\crash_loop.py --runs 100 --report .bench\crash-loop.json
python benchmarks\soak.py --seconds 3600 --rate 200 --report .bench\soak-1h.json
python benchmarks\concurrency_torture.py --threads 16 --operations 500 --report .bench\concurrency.json
```

## Litestream

Template config lives at `docs/templates/litestream.yml`.

Use it as a starting point. Do not expose credentials in the repo.

Operational rule:

- local crash durability is pyInfra + SQLite
- disaster durability is backup/replication + restore drills
