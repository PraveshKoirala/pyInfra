"""SQLite persistence for pyInfra.

This module owns connection setup and table migrations. Domain modules call small
methods here instead of embedding SQL throughout the codebase.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Iterable

from ..clock import now_ms
from ..errors import PersistenceError

SCHEMA_VERSION = 13


class SQLiteStore:
    """Small wrapper around one SQLite connection."""

    def __init__(self, db_path: str, timeout: float = 30.0, synchronous: str = "NORMAL") -> None:
        self.db_path = db_path
        synchronous = synchronous.upper()
        if synchronous not in {"NORMAL", "FULL", "EXTRA"}:
            raise ValueError("synchronous must be NORMAL, FULL, or EXTRA.")
        self.synchronous = synchronous
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(db_path, timeout=timeout, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.configure()
        self.migrate()

    def configure(self) -> None:
        self.conn.execute("PRAGMA journal_mode=WAL")
        # NORMAL in WAL survives process crash but recent commits can be lost on
        # power loss/OS crash; FULL/EXTRA fsync per commit. See docs/durability.md.
        self.conn.execute(f"PRAGMA synchronous={self.synchronous}")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=30000")

    def migrate(self) -> None:
        existing = self._read_schema_version()
        if existing is not None and existing > SCHEMA_VERSION:
            raise PersistenceError(
                f"database schema is v{existing} but this pyInfra build supports "
                f"up to v{SCHEMA_VERSION}. Upgrade pyinfra-rt before opening this "
                "file; opening a newer schema with an older library risks silent "
                "data corruption."
            )
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS pyinfra_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS kv_entries (
                namespace TEXT NOT NULL,
                key TEXT NOT NULL,
                value BLOB NOT NULL,
                serializer TEXT NOT NULL,
                expires_at INTEGER,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY (namespace, key)
            );

            CREATE INDEX IF NOT EXISTS idx_kv_entries_expires_at
            ON kv_entries(expires_at);

            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                queue TEXT NOT NULL,
                job_type TEXT NOT NULL,
                payload BLOB,
                serializer TEXT,
                status TEXT NOT NULL,
                priority INTEGER NOT NULL DEFAULT 0,
                run_at INTEGER NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL DEFAULT 3,
                idempotency_key TEXT,
                worker_id TEXT,
                claimed_at INTEGER,
                claim_deadline INTEGER,
                last_error TEXT,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_jobs_claim
            ON jobs(queue, status, run_at, priority);

            CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_idempotency
            ON jobs(queue, idempotency_key)
            WHERE idempotency_key IS NOT NULL;

            CREATE TABLE IF NOT EXISTS outbox_items (
                id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                payload BLOB,
                serializer TEXT,
                status TEXT NOT NULL,
                run_at INTEGER NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL DEFAULT 3,
                idempotency_key TEXT,
                worker_id TEXT,
                claimed_at INTEGER,
                claim_deadline INTEGER,
                last_error TEXT,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_outbox_claim
            ON outbox_items(status, run_at, created_at);

            CREATE UNIQUE INDEX IF NOT EXISTS idx_outbox_idempotency
            ON outbox_items(idempotency_key)
            WHERE idempotency_key IS NOT NULL;

            CREATE TABLE IF NOT EXISTS idempotency_entries (
                namespace TEXT NOT NULL,
                key TEXT NOT NULL,
                fingerprint TEXT,
                status TEXT NOT NULL,
                result BLOB,
                serializer TEXT,
                error TEXT,
                expires_at INTEGER,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY (namespace, key)
            );

            CREATE INDEX IF NOT EXISTS idx_idempotency_expires_at
            ON idempotency_entries(expires_at);

            CREATE TABLE IF NOT EXISTS schedules (
                name TEXT PRIMARY KEY,
                schedule_type TEXT NOT NULL,
                job_type TEXT NOT NULL,
                payload BLOB,
                serializer TEXT,
                queue TEXT NOT NULL,
                interval_ms INTEGER,
                next_run_at INTEGER,
                misfire_policy TEXT NOT NULL DEFAULT 'catch_up_once',
                paused INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_schedules_due
            ON schedules(paused, next_run_at);

            CREATE TABLE IF NOT EXISTS events (
                id TEXT PRIMARY KEY,
                position INTEGER NOT NULL UNIQUE,
                stream TEXT NOT NULL,
                event_type TEXT NOT NULL,
                payload BLOB,
                serializer TEXT,
                correlation_id TEXT,
                causation_id TEXT,
                created_at INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_events_stream_position
            ON events(stream, position);

            CREATE TABLE IF NOT EXISTS audit_records (
                id TEXT PRIMARY KEY,
                action TEXT NOT NULL,
                actor TEXT,
                resource TEXT,
                payload BLOB,
                serializer TEXT,
                correlation_id TEXT,
                created_at INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_audit_action_created
            ON audit_records(action, created_at);

            CREATE INDEX IF NOT EXISTS idx_audit_actor_created
            ON audit_records(actor, created_at);

            CREATE TABLE IF NOT EXISTS metric_rollups (
                name TEXT NOT NULL,
                kind TEXT NOT NULL,
                tags_key TEXT NOT NULL,
                tags BLOB NOT NULL,
                serializer TEXT NOT NULL,
                value REAL,
                count INTEGER NOT NULL DEFAULT 0,
                total REAL NOT NULL DEFAULT 0,
                min REAL,
                max REAL,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY (name, kind, tags_key)
            );

            CREATE TABLE IF NOT EXISTS rate_limit_windows (
                namespace TEXT NOT NULL,
                key TEXT NOT NULL,
                window_ms INTEGER NOT NULL,
                window_start INTEGER NOT NULL,
                count INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY (namespace, key, window_ms, window_start)
            );

            CREATE INDEX IF NOT EXISTS idx_rate_limit_windows_updated
            ON rate_limit_windows(updated_at);

            CREATE TABLE IF NOT EXISTS workflow_runs (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                key TEXT NOT NULL,
                status TEXT NOT NULL,
                input BLOB,
                input_serializer TEXT,
                result BLOB,
                result_serializer TEXT,
                error TEXT,
                wake_at INTEGER,
                waiting_event TEXT,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                UNIQUE(name, key)
            );

            CREATE INDEX IF NOT EXISTS idx_workflow_runs_status_wake
            ON workflow_runs(status, wake_at);

            CREATE INDEX IF NOT EXISTS idx_workflow_runs_waiting_event
            ON workflow_runs(waiting_event);

            CREATE TABLE IF NOT EXISTS workflow_steps (
                run_id TEXT NOT NULL,
                name TEXT NOT NULL,
                status TEXT NOT NULL,
                result BLOB,
                serializer TEXT,
                error TEXT,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY(run_id, name),
                FOREIGN KEY(run_id) REFERENCES workflow_runs(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS workflow_events (
                name TEXT PRIMARY KEY,
                payload BLOB,
                serializer TEXT,
                created_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS feature_flags (
                name TEXT PRIMARY KEY,
                enabled INTEGER NOT NULL DEFAULT 1,
                rollout REAL NOT NULL DEFAULT 1.0,
                targeting BLOB,
                serializer TEXT,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                data BLOB,
                serializer TEXT,
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_sessions_user_id ON sessions(user_id);
            CREATE INDEX IF NOT EXISTS idx_sessions_expires ON sessions(expires_at);

            CREATE TABLE IF NOT EXISTS counters (
                name TEXT PRIMARY KEY,
                value INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS counter_hourly (
                name TEXT NOT NULL,
                hour INTEGER NOT NULL,
                count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(name, hour)
            );

            CREATE TABLE IF NOT EXISTS leaderboard_entries (
                board TEXT NOT NULL,
                member TEXT NOT NULL,
                score REAL NOT NULL,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY(board, member)
            );

            CREATE INDEX IF NOT EXISTS idx_leaderboard_score ON leaderboard_entries(board, score);

            CREATE TABLE IF NOT EXISTS app_config (
                key TEXT PRIMARY KEY,
                value BLOB,
                serializer TEXT,
                secret INTEGER NOT NULL DEFAULT 0,
                description TEXT,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS search_docs (
                collection TEXT NOT NULL,
                doc_id TEXT NOT NULL,
                text TEXT NOT NULL,
                metadata BLOB,
                serializer TEXT,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY(collection, doc_id)
            );

            CREATE TABLE IF NOT EXISTS webhook_endpoints (
                id TEXT PRIMARY KEY,
                owner_id TEXT NOT NULL,
                url TEXT NOT NULL,
                events TEXT,
                secret TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                description TEXT,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_webhook_endpoints_owner ON webhook_endpoints(owner_id);
            CREATE INDEX IF NOT EXISTS idx_webhook_endpoints_enabled ON webhook_endpoints(enabled);

            CREATE TABLE IF NOT EXISTS api_keys (
                id TEXT PRIMARY KEY,
                owner_id TEXT NOT NULL,
                name TEXT,
                key_hash TEXT NOT NULL UNIQUE,
                scopes TEXT,
                revoked INTEGER NOT NULL DEFAULT 0,
                last_used_at INTEGER,
                expires_at INTEGER,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_api_keys_owner ON api_keys(owner_id);
            CREATE INDEX IF NOT EXISTS idx_api_keys_hash ON api_keys(key_hash);

            CREATE TABLE IF NOT EXISTS progress_tasks (
                task_id TEXT PRIMARY KEY,
                status TEXT NOT NULL DEFAULT 'running',
                current INTEGER NOT NULL DEFAULT 0,
                total INTEGER,
                message TEXT,
                label TEXT,
                metadata BLOB,
                serializer TEXT,
                started_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                completed_at INTEGER
            );

            CREATE INDEX IF NOT EXISTS idx_progress_status ON progress_tasks(status);

            CREATE TABLE IF NOT EXISTS tenants (
                tenant_id TEXT PRIMARY KEY,
                name TEXT,
                plan TEXT,
                status TEXT NOT NULL DEFAULT 'active',
                metadata BLOB,
                serializer TEXT,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_tenants_status ON tenants(status);

            CREATE TABLE IF NOT EXISTS documents (
                collection TEXT NOT NULL,
                id         TEXT NOT NULL,
                data       TEXT NOT NULL,          -- full JSON document, includes "_id"
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY (collection, id)
            );

            CREATE INDEX IF NOT EXISTS idx_documents_collection ON documents(collection);

            CREATE TABLE IF NOT EXISTS document_indexes (
                collection TEXT NOT NULL,
                field      TEXT NOT NULL,
                unique_ix  INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL,
                PRIMARY KEY (collection, field)
            );

            CREATE TABLE IF NOT EXISTS change_log (
                seq        INTEGER PRIMARY KEY,   -- == Change.seq (assigned by ChangesDomain, not autoinc)
                op         TEXT NOT NULL,
                domain     TEXT NOT NULL,
                collection TEXT NOT NULL,
                key        TEXT NOT NULL,
                value      BLOB,                  -- serialized new value, or NULL
                serializer TEXT,
                value_omitted INTEGER NOT NULL DEFAULT 0,
                ts         INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_change_log_filter
            ON change_log(domain, collection, seq);

            CREATE TABLE IF NOT EXISTS vault_entries (
                name TEXT PRIMARY KEY,
                ciphertext BLOB NOT NULL,
                key_id TEXT NOT NULL,
                created_at INTEGER,
                updated_at INTEGER
            );
            """
        )
        # FTS5 virtual table must be created outside executescript
        self.conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS search_fts "
            "USING fts5(collection UNINDEXED, doc_id UNINDEXED, text, tokenize='porter ascii')"
        )
        columns = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(schedules)").fetchall()
        }
        if "misfire_policy" not in columns:
            self.conn.execute("ALTER TABLE schedules ADD COLUMN misfire_policy TEXT NOT NULL DEFAULT 'catch_up_once'")
        if "cron_expr" not in columns:
            self.conn.execute("ALTER TABLE schedules ADD COLUMN cron_expr TEXT")
        self._recreate_document_indexes()
        self.conn.execute(
            """
            INSERT INTO pyinfra_meta(key, value, updated_at)
            VALUES('schema_version', ?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
            """,
            (str(SCHEMA_VERSION), now_ms()),
        )

    def _read_schema_version(self) -> int | None:
        """Return the stored schema version, or None for a fresh/pre-meta database."""
        table = self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='pyinfra_meta'"
        ).fetchone()
        if table is None:
            return None
        row = self.conn.execute(
            "SELECT value FROM pyinfra_meta WHERE key='schema_version'"
        ).fetchone()
        if row is None:
            return None
        try:
            return int(row["value"])
        except (TypeError, ValueError):
            return None

    def _recreate_document_indexes(self) -> None:
        """Recreate real SQLite expression indexes for every registered docs field
        index. The ``document_indexes`` registry is the source of truth so indexes
        survive a reopen even though DocsDomain.create_index builds them lazily.
        Import is local to avoid a circular dependency.
        """
        from ..domains.docs.api import document_index_sql

        rows = self.conn.execute(
            "SELECT collection, field, unique_ix FROM document_indexes"
        ).fetchall()
        for row in rows:
            self.conn.execute(
                document_index_sql(row["collection"], row["field"], bool(row["unique_ix"]))
            )

    def execute(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        return self.conn.execute(sql, params)

    def executemany(self, sql: str, params: Iterable[tuple]) -> sqlite3.Cursor:
        return self.conn.executemany(sql, params)

    def begin(self) -> None:
        self.conn.execute("BEGIN IMMEDIATE")

    def commit(self) -> None:
        self.conn.execute("COMMIT")

    def rollback(self) -> None:
        self.conn.execute("ROLLBACK")

    def backup(self, path: str) -> None:
        destination = sqlite3.connect(path)
        try:
            self.conn.backup(destination)
        finally:
            destination.close()

    def checkpoint(self, mode: str = "TRUNCATE") -> list[sqlite3.Row]:
        mode = mode.upper()
        if mode not in {"PASSIVE", "FULL", "RESTART", "TRUNCATE"}:
            raise ValueError("checkpoint mode must be PASSIVE, FULL, RESTART, or TRUNCATE.")
        return self.conn.execute(f"PRAGMA wal_checkpoint({mode})").fetchall()

    def vacuum(self) -> None:
        self.conn.execute("VACUUM")

    def close(self) -> None:
        self.conn.close()





