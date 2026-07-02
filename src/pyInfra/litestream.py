"""LiteStream integration for pyInfra.

LiteStream (https://litestream.io) continuously replicates SQLite WAL changes
to object storage. This module provides:
  - LitestreamConfig: configuration dataclass
  - LitestreamProcess: subprocess lifecycle manager
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from .clock import now_ms
from .errors import PyInfraError


class LitestreamError(PyInfraError):
    """Raised when LiteStream binary is missing or a command fails."""


# Object-storage replica schemes that litestream parses fine as a *positional*
# REPLICA_URL on the command line (verified against litestream 0.5.12). Anything
# not in this set is treated as a local filesystem ("file") replica and driven
# through a generated config file instead (see _is_file_replica / _write_config).
_CLOUD_SCHEMES = frozenset(
    {"s3", "gcs", "gs", "abs", "azblob", "azure", "sftp", "https", "http", "nats"}
)

# Matches a Windows drive-letter path, e.g. "C:\..." or "C:/...".
_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")


@dataclass
class LitestreamConfig:
    """Configuration for LiteStream replication.

    Usage::

        from pyInfra.litestream import LitestreamConfig

        infra = Infra(
            "app.db",
            litestream=LitestreamConfig(
                replica_url="s3://my-bucket/app.db",
                restore_if_missing=True,
                env={"AWS_ACCESS_KEY_ID": "...", "AWS_SECRET_ACCESS_KEY": "..."},
            )
        )
    """

    replica_url: str
    """Replica destination URL. Examples:
       s3://bucket/path/db
       gcs://bucket/path/db
       abs://account@container/path/db
       file:///backup/path/db
    """

    binary: str = "litestream"
    """Path to litestream binary, or just 'litestream' if on PATH."""

    restore_if_missing: bool = True
    """If True and the DB file doesn't exist, run 'litestream restore' before opening."""

    auto_start: bool = True
    """If True, start the replication subprocess when Infra starts background loops,
    or immediately if start_background=True."""

    env: dict[str, str] = field(default_factory=dict)
    """Extra environment variables for the litestream subprocess.
    Typically AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, AWS_REGION, etc."""

    retention: str | None = None
    """Retention period for old snapshots, e.g. '24h', '7d'. None = litestream default."""

    sync_interval: str | None = None
    """How often to sync WAL to replica, e.g. '1s'. None = litestream default (1s)."""

    restore_timeout: float = 300.0
    """Seconds to wait for restore to complete before giving up."""

    monitor_interval: float = 5.0
    """How often the monitor thread checks if the litestream process is alive."""

    restart_on_crash: bool = True
    """If True, automatically restart litestream if the process dies unexpectedly."""


class LitestreamProcess:
    """Manages the litestream replicate subprocess lifecycle."""

    def __init__(self, db_path: str, config: LitestreamConfig) -> None:
        self._db_path = db_path
        self._config = config
        self._process: subprocess.Popen | None = None
        self._started_at: int | None = None
        self._stop_event = threading.Event()
        self._monitor_thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._errors: list[str] = []
        self._tmp_config_path: str | None = None

    # ------------------------------------------------------------------
    # Binary resolution
    # ------------------------------------------------------------------

    def _resolve_binary(self) -> str:
        """Return full path to litestream binary or raise LitestreamError."""
        binary = self._config.binary
        resolved = shutil.which(binary)
        if resolved:
            return resolved
        if os.path.isfile(binary) and os.access(binary, os.X_OK):
            return binary
        raise LitestreamError(
            f"LiteStream binary not found: {binary!r}. "
            "Install from https://litestream.io/install/ or set LitestreamConfig.binary "
            "to the full path."
        )

    # ------------------------------------------------------------------
    # Environment
    # ------------------------------------------------------------------

    def _build_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env.update(self._config.env)
        return env

    # ------------------------------------------------------------------
    # File-replica detection & config generation
    #
    # litestream's positional ``file://`` REPLICA_URL is broken on Windows
    # (``file://C:\...`` -> "invalid port"; ``file:///C:/...`` -> mangled
    # ``C:\C:\...``). Cloud URLs (s3://, gcs://, abs://, ...) parse fine
    # positionally. So for *file* replicas we generate a litestream config file
    # (``type: file`` + ``path:`` with forward-slash absolute paths), which is
    # verified to work on Windows in 0.5.12, and drive replicate/restore via
    # ``-config`` instead of a positional URL.
    # ------------------------------------------------------------------

    def _is_file_replica(self) -> bool:
        """True if the replica URL refers to a local filesystem path.

        A replica is a "file replica" if it uses the ``file:`` scheme OR looks
        like a local path (drive letter, leading slash, or ``./`` / ``.\\``) OR
        carries no recognised cloud scheme at all. Known cloud schemes
        (s3://, gcs://, gs://, abs://, azblob://, ...) use the positional form.
        """
        url = self._config.replica_url
        if url.startswith("file:"):
            return True
        if _DRIVE_RE.match(url):
            return True
        if url.startswith(("/", "./", ".\\", "\\")):
            return True
        # Scheme-like prefix ("scheme://...")? Treat as file only if not cloud.
        scheme = urlparse(url).scheme.lower()
        if scheme and scheme in _CLOUD_SCHEMES:
            return False
        if scheme and "://" in url:
            # Some other URL scheme we don't manage as a file replica.
            return False
        # No scheme at all -> a bare local path (relative or absolute).
        return True

    def _local_replica_path(self) -> str:
        """Resolve the replica URL to a forward-slash absolute filesystem path."""
        url = self._config.replica_url
        if url.startswith("file:"):
            parsed = urlparse(url)
            raw = unquote(parsed.path)
            # On Windows, file:///C:/x yields path "/C:/x" -> strip leading slash.
            if _DRIVE_RE.match(raw.lstrip("/")) and raw.startswith("/"):
                raw = raw.lstrip("/")
            # Handle file://host/share or file://C:/... edge cases.
            if parsed.netloc and not _DRIVE_RE.match(raw.lstrip("/")):
                raw = f"//{parsed.netloc}{raw}"
            path = raw
        else:
            path = url
        return Path(path).resolve().as_posix()

    def _db_path_posix(self) -> str:
        return Path(self._db_path).resolve().as_posix()

    def _write_config(self) -> str:
        """Write a litestream config file for the file replica; return its path.

        The config is written without a BOM (PowerShell's ``Out-File -Encoding
        utf8`` adds one, which breaks litestream's YAML parser) and reused for
        the lifetime of this process; it is removed on stop().
        """
        db_posix = self._db_path_posix()
        replica_posix = self._local_replica_path()
        lines = [
            "dbs:",
            f'  - path: "{db_posix}"',
            "    replicas:",
            "      - type: file",
            f'        path: "{replica_posix}"',
        ]
        # retention & sync-interval are valid *config* keys in 0.5.x (the CLI
        # flags were removed); honour them here on the file-replica path.
        if self._config.retention:
            lines.append(f"        retention: {self._config.retention}")
        if self._config.sync_interval:
            lines.append(f"        sync-interval: {self._config.sync_interval}")
        content = "\n".join(lines) + "\n"

        # Drop any prior config (e.g. left over from a crash-restart) first.
        self._cleanup_config()
        fd, tmp_path = tempfile.mkstemp(
            prefix="pyinfra-litestream-", suffix=".yml"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(content)
        except Exception:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            raise
        self._tmp_config_path = tmp_path
        return tmp_path

    def _cleanup_config(self) -> None:
        if self._tmp_config_path is not None:
            try:
                os.remove(self._tmp_config_path)
            except OSError:
                pass
            self._tmp_config_path = None

    # ------------------------------------------------------------------
    # Restore
    # ------------------------------------------------------------------

    def restore_if_needed(self) -> bool:
        """Run 'litestream restore' if DB is missing and restore_if_missing=True.

        Returns True if a restore was performed, False if skipped.
        Raises LitestreamError if restore fails.
        """
        if not self._config.restore_if_missing:
            return False
        if Path(self._db_path).exists():
            return False

        binary = self._resolve_binary()
        if self._is_file_replica():
            # File replica: drive restore via a generated config file. The
            # positional argument is the db path *key* from the config.
            cfg = self._write_config()
            cmd = [
                binary,
                "restore",
                "-config",
                cfg,
                "-if-replica-exists",
                "-o",
                self._db_path,
                self._db_path_posix(),
            ]
        else:
            # Cloud replica: positional REPLICA_URL form (works as-is).
            cmd = [
                binary,
                "restore",
                "-if-replica-exists",
                "-o",
                self._db_path,
                self._config.replica_url,
            ]

        env = self._build_env()
        try:
            result = subprocess.run(
                cmd,
                env=env,
                capture_output=True,
                text=True,
                timeout=self._config.restore_timeout,
            )
        except subprocess.TimeoutExpired:
            raise LitestreamError(
                f"litestream restore timed out after {self._config.restore_timeout}s"
            )
        except FileNotFoundError:
            raise LitestreamError(f"LiteStream binary not found: {binary!r}")
        finally:
            # restore is one-shot: drop any config file we generated for it.
            self._cleanup_config()

        if result.returncode != 0:
            raise LitestreamError(
                f"litestream restore failed (exit {result.returncode}):\n"
                f"stdout: {result.stdout}\nstderr: {result.stderr}"
            )

        return True

    # ------------------------------------------------------------------
    # Replicate process
    # ------------------------------------------------------------------

    def _build_replicate_cmd(self, binary: str) -> list[str]:
        # File replica: drive replication via a generated config file (the
        # positional file:// URL is broken on Windows). retention/sync-interval
        # are carried as per-replica config keys in _write_config().
        if self._is_file_replica():
            cfg = self._write_config()
            return [binary, "replicate", "-config", cfg]

        # Cloud replica: positional DB_PATH REPLICA_URL form.
        #
        # NOTE (litestream >= 0.5): the `-retention` and `-sync-interval`
        # CLI flags were REMOVED from `replicate` (verified against 0.5.12:
        # both yield "flag provided but not defined"). They are config-file-only
        # now, so we must NOT pass them positionally or replication fails to
        # start. When set on a cloud replica they are therefore not applied via
        # the CLI; use the file-replica config path or a user config file to
        # honour them. (Fix: previously this emitted invalid `-sync-interval`
        # — and `-retention` — flags.)
        return [binary, "replicate", self._db_path, self._config.replica_url]

    def start(self) -> None:
        """Start the litestream replicate subprocess."""
        with self._lock:
            if self._process is not None and self._process.poll() is None:
                return  # already running

            binary = self._resolve_binary()
            cmd = self._build_replicate_cmd(binary)
            env = self._build_env()

            self._stop_event.clear()
            self._process = subprocess.Popen(
                cmd,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            self._started_at = now_ms()

        # Start monitor thread
        self._monitor_thread = threading.Thread(
            name="pyInfra-litestream-monitor",
            target=self._monitor_loop,
            daemon=True,
        )
        self._monitor_thread.start()

    def stop(self, timeout: float = 10.0) -> None:
        """Stop the litestream process gracefully."""
        self._stop_event.set()
        with self._lock:
            proc = self._process
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        if self._monitor_thread is not None:
            self._monitor_thread.join(timeout=timeout)
        # Drop any generated config file once replication has stopped.
        self._cleanup_config()

    def _monitor_loop(self) -> None:
        """Watch the litestream process and restart it if it crashes."""
        while not self._stop_event.wait(self._config.monitor_interval):
            with self._lock:
                proc = self._process
            if proc is None:
                break
            rc = proc.poll()
            if rc is not None and not self._stop_event.is_set():
                # Process died unexpectedly
                msg = f"litestream exited with code {rc} at {now_ms()}"
                self._errors.append(msg)
                if self._config.restart_on_crash:
                    try:
                        self.start()
                    except LitestreamError as e:
                        self._errors.append(f"restart failed: {e}")

    # ------------------------------------------------------------------
    # Status
    # ------------------------------------------------------------------

    @property
    def running(self) -> bool:
        with self._lock:
            return self._process is not None and self._process.poll() is None

    @property
    def pid(self) -> int | None:
        with self._lock:
            if self._process is not None and self._process.poll() is None:
                return self._process.pid
        return None

    def status(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "pid": self.pid,
            "replica_url": self._config.replica_url,
            "started_at": self._started_at,
            "errors": list(self._errors[-10:]),  # last 10 errors
        }
