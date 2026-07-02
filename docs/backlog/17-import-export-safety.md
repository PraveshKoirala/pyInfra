---
title: "Import/export safety: versioned, checksummed, dry-runnable migration seams"
labels: hardening
milestone: Operational hardening
---
**Read #1 first.** Roadmap item 5. Export/import (`Infra.export` / `Infra.import_records`)
is the migration seam the whole graduation story leans on. Today a JSONL file carries no
schema version, no integrity check, and import mutates immediately. Make the seam
production-grade.

## Scope

1. **Envelope header line** (first JSONL line, self-describing):
   `{"pyinfra_export": 1, "schema_version": 13, "domain": "kv", "count": N, "sha256": "..."}`.
   Old headerless files must still import (backward compatibility is mandatory —
   a frozen test pins it).
2. **Checksum:** sha256 over the record lines; verified before any mutation unless
   `verify_checksum=False` is explicitly passed.
3. **Dry-run:** `import_records(..., dry_run=True)` → full validation + conflict report
   (would-insert / would-update / conflicts by key), zero writes. The report format is a
   documented dict, not free text.
4. **Pre-validation:** every record validated against the domain's expected shape
   *before* the first write. A file that fails validation at record 40,000 must leave
   the database untouched — validate-all-then-write-all, or write inside one strict
   transaction; pick per domain size profile and document the memory tradeoff.
5. **Resumability for large files:** at minimum, deterministic "imported N of M, safe
   to re-run with mode=upsert" semantics documented and tested; full checkpoint/resume
   optional (document the decision either way).
6. Schema-version mismatch on import: newer-than-library refuses (mirror the open guard
   in `src/pyInfra/persistence/sqlite_store.py`); older triggers per-domain upgrade
   hooks or an explicit clear error. No silent best-effort.

## Rejected shortcuts

- Validating lazily during writes ("it failed at record 40k, the user can clean up") —
  the atomicity requirement above exists precisely because someone will try this.
- Checksums computed but not verified by default.
- Breaking old export files (the header must be additive).
- Loading the whole file into memory to "simplify" — stream; exports are how big
  datasets leave; memory-first does not mean memory-only.

## Acceptance criteria

- [ ] All six features frozen-tested, including: corrupted checksum refused, truncated
      file refused untouched, dry-run mutates nothing (assert byte-identical DB),
      headerless legacy import works
- [ ] CLI (`pyinfra-rt export/import`) gains `--dry-run` and surfaces the report
- [ ] Docs: migration guide updated per domain
- [ ] Gate stack green; audit entry
