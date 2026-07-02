"""Tests for LiteStream integration.

These tests verify Python-level logic without requiring the litestream
binary to be installed. Subprocess calls are mocked.
"""
from __future__ import annotations
import subprocess
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

try:
    from helpers import temp_folder
except ImportError:
    from tests.helpers import temp_folder

from pyInfra import Infra, LitestreamConfig
from pyInfra.litestream import LitestreamError, LitestreamProcess


class TestLitestreamConfig:
    def test_default_values(self):
        cfg = LitestreamConfig(replica_url="s3://bucket/db")
        assert cfg.binary == "litestream"
        assert cfg.restore_if_missing is True
        assert cfg.auto_start is True
        assert cfg.env == {}
        assert cfg.restart_on_crash is True

    def test_custom_values(self):
        cfg = LitestreamConfig(
            replica_url="gcs://bucket/db",
            binary="/usr/local/bin/litestream",
            restore_if_missing=False,
            auto_start=False,
            env={"AWS_REGION": "us-east-1"},
            retention="24h",
        )
        assert cfg.replica_url == "gcs://bucket/db"
        assert cfg.restore_if_missing is False
        assert cfg.retention == "24h"


class TestLitestreamProcess:
    def test_binary_not_found_raises(self, tmp_path):
        cfg = LitestreamConfig(
            replica_url="s3://bucket/db",
            binary="litestream_does_not_exist_xyz",
        )
        proc = LitestreamProcess(str(tmp_path / "db.sqlite"), cfg)
        with pytest.raises(LitestreamError, match="not found"):
            proc._resolve_binary()

    def test_restore_skipped_if_db_exists(self, tmp_path):
        db_path = str(tmp_path / "existing.db")
        Path(db_path).touch()  # DB already exists
        cfg = LitestreamConfig(replica_url="s3://bucket/db", restore_if_missing=True)
        proc = LitestreamProcess(db_path, cfg)
        # Should return False (skipped) without calling the binary
        result = proc.restore_if_needed()
        assert result is False

    def test_restore_skipped_if_disabled(self, tmp_path):
        db_path = str(tmp_path / "missing.db")
        # DB does NOT exist
        cfg = LitestreamConfig(replica_url="s3://bucket/db", restore_if_missing=False)
        proc = LitestreamProcess(db_path, cfg)
        result = proc.restore_if_needed()
        assert result is False

    def test_restore_calls_subprocess(self, tmp_path):
        db_path = str(tmp_path / "missing.db")
        cfg = LitestreamConfig(
            replica_url="s3://bucket/db",
            binary="litestream",
            restore_if_missing=True,
        )
        proc = LitestreamProcess(db_path, cfg)
        mock_result = MagicMock()
        mock_result.returncode = 0
        mock_result.stdout = ""
        mock_result.stderr = ""
        with patch("shutil.which", return_value="/usr/bin/litestream"), \
             patch("subprocess.run", return_value=mock_result) as mock_run:
            result = proc.restore_if_needed()
            assert result is True
            cmd = mock_run.call_args[0][0]
            assert "restore" in cmd
            assert db_path in cmd
            assert "s3://bucket/db" in cmd

    def test_restore_raises_on_nonzero_exit(self, tmp_path):
        db_path = str(tmp_path / "missing.db")
        cfg = LitestreamConfig(replica_url="s3://bucket/db", binary="litestream")
        proc = LitestreamProcess(db_path, cfg)
        mock_result = MagicMock()
        mock_result.returncode = 1
        mock_result.stdout = "error output"
        mock_result.stderr = "some error"
        with patch("shutil.which", return_value="/usr/bin/litestream"), \
             patch("subprocess.run", return_value=mock_result):
            with pytest.raises(LitestreamError, match="failed"):
                proc.restore_if_needed()

    def test_start_launches_subprocess(self, tmp_path):
        db_path = str(tmp_path / "db.sqlite")
        cfg = LitestreamConfig(
            replica_url="s3://bucket/db",
            binary="litestream",
            monitor_interval=999.0,  # don't let monitor fire during test
        )
        proc = LitestreamProcess(db_path, cfg)
        mock_popen = MagicMock()
        mock_popen.poll.return_value = None  # still running
        mock_popen.pid = 99999
        with patch("shutil.which", return_value="/usr/bin/litestream"), \
             patch("subprocess.Popen", return_value=mock_popen):
            proc.start()
            assert proc.running is True
            assert proc.pid == 99999

    def test_stop_terminates_process(self, tmp_path):
        db_path = str(tmp_path / "db.sqlite")
        cfg = LitestreamConfig(
            replica_url="s3://bucket/db",
            binary="litestream",
            monitor_interval=999.0,
        )
        proc = LitestreamProcess(db_path, cfg)
        mock_popen = MagicMock()
        mock_popen.poll.return_value = None
        mock_popen.pid = 99999
        with patch("shutil.which", return_value="/usr/bin/litestream"), \
             patch("subprocess.Popen", return_value=mock_popen):
            proc.start()
            proc.stop()
            mock_popen.terminate.assert_called_once()

    def test_status_when_not_configured(self, tmp_path):
        with Infra(str(tmp_path / "db.db")) as infra:
            status = infra.litestream_status()
            assert status["running"] is False
            assert status["replica_url"] is None

    def test_infra_litestream_status_with_config(self, tmp_path):
        """Infra with litestream config reports correct status."""
        db_path = str(tmp_path / "db.db")
        cfg = LitestreamConfig(
            replica_url="s3://bucket/db",
            restore_if_missing=False,  # don't try to restore
            auto_start=False,           # don't auto-start process
        )
        mock_popen = MagicMock()
        mock_popen.poll.return_value = None
        with patch("shutil.which", return_value="/usr/bin/litestream"), \
             patch("subprocess.Popen", return_value=mock_popen):
            with Infra(db_path, litestream=cfg) as infra:
                status = infra.litestream_status()
                assert status["replica_url"] == "s3://bucket/db"
                assert status["running"] is False  # auto_start=False

    def test_start_litestream_raises_without_config(self, tmp_path):
        with Infra(str(tmp_path / "db.db")) as infra:
            with pytest.raises(RuntimeError, match="No LitestreamConfig"):
                infra.start_litestream()

    def test_restore_before_open_ordering(self, tmp_path):
        """Restore must be called before SQLiteStore opens the connection.

        Ordering is asserted via an event log, not timestamps: on Windows,
        time.monotonic() ticks every ~15.6ms before Python 3.13, so two
        correctly-ordered calls can land on the SAME clock value (caught by
        CI on windows/py3.11-3.12; see docs/AUDIT_LOG.md E037).
        """
        db_path = str(tmp_path / "missing.db")
        call_order = []

        cfg = LitestreamConfig(
            replica_url="s3://bucket/db",
            restore_if_missing=True,
            auto_start=False,
        )

        import pyInfra.persistence.sqlite_store as ss_module
        import pyInfra.infra as infra_module
        OriginalStore = ss_module.SQLiteStore

        class TrackingStore(OriginalStore):
            def __init__(self, *args, **kwargs):
                call_order.append("store_open")
                super().__init__(*args, **kwargs)

        mock_result = MagicMock()
        mock_result.returncode = 0
        mock_result.stdout = ""
        mock_result.stderr = ""

        def mock_restore(*args, **kwargs):
            call_order.append("restore")
            return mock_result

        with patch("shutil.which", return_value="/usr/bin/litestream"), \
             patch("subprocess.run", side_effect=mock_restore), \
             patch.object(infra_module, "SQLiteStore", TrackingStore):
            with Infra(db_path, litestream=cfg):
                assert call_order == ["restore", "store_open"], \
                    "Restore must happen BEFORE SQLiteStore opens"
