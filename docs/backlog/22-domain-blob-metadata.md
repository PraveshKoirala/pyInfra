---
title: "New domain: infra.blobs — blob/file metadata registry (bytes stay external)"
labels: new-domain
milestone: Domain completeness
---
**Read #1 first. Full rigor loop applies.** SaaS apps track uploads: who owns this
file, where does it live, what is its hash, when can it be deleted. The metadata is
operational state (belongs here); the bytes are not (they belong on disk/S3).

## Design constraints (spec first: `docs/specs/blobs_domain.md`)

1. **pyInfra stores metadata only.** `register(key, *, size, sha256, backend, location,
   owner_id=None, tenant_id=None, meta=None)` → strict-durability row. A helper
   `register_file(path)` may hash+stat a local file (streaming hash — never read the
   whole file into memory), but no storage backend implementations in core.
2. Content addressing: sha256 is required, indexed, and queryable
   (`find_by_hash`) — dedup workflows need it. Verify helper: `verify(key,
   stream_or_path)` recomputes and compares (streaming, constant-time compare
   unnecessary — document why: hashes aren't secrets).
3. **Lifecycle is the point:** `mark_deleted(key)` → tombstone state; a
   reaper hook lists tombstoned blobs so *user code* deletes the actual bytes, then
   `purge(key)` removes metadata. Never delete bytes yourself (core owns no backend
   credentials); never purge metadata before the user confirms byte deletion —
   dangling bytes cost money, dangling metadata costs nothing; the ordering is a
   deliberate one-way door. Spell this out in docs.
4. **Tenant integration is mandatory, not optional:** `infra.tenants` GDPR export must
   include blob metadata; tenant purge must tombstone the tenant's blobs and surface
   them in the reaper list (test this end-to-end against the existing tenants domain —
   an agent that ships blobs without touching tenants has missed the requirement).
5. Quotas: per-owner/per-tenant total-bytes accounting with `BackpressureError` on
   configurable caps (`register` maintains rollups; deletion returns quota).

## Rejected shortcuts

- Storing blob bytes in SQLite ("it supports BLOBs") — explicitly rejected; document
  the one narrow exception if the council wants one (e.g., <4KB thumbnails) — default no.
- Skipping the tenants integration (see above — it is in the acceptance criteria
  precisely because it is the part that crosses module boundaries).
- Hashing by loading files into memory; streaming or nothing.

## Acceptance criteria

- [ ] Spec approved; schema migration additive (SCHEMA_VERSION bump)
- [ ] Frozen tests: lifecycle state machine, hash verify (incl. mismatch), quotas,
      tenant export/purge integration, crash during register (kill pattern)
- [ ] Hypothesis: lifecycle interleavings vs model
- [ ] Tier-3 marking; docs incl. the bytes-ordering doctrine; gates green; audit entry
