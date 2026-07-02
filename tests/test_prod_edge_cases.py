"""Production validation: edge cases in critical code paths."""
from __future__ import annotations
import datetime
import pytest

try:
    from helpers import temp_folder
except ImportError:
    from tests.helpers import temp_folder

from pyInfra import Infra
from pyInfra.cron import next_cron_ms, validate_cron


class TestCronEdgeCases:

    def test_leap_day(self):
        """Feb 29 must only fire on actual leap years."""
        # 2024 is a leap year. Get next fire after Feb 28 2024.
        ref = int(datetime.datetime(2024, 2, 28, 23, 59, tzinfo=datetime.timezone.utc).timestamp() * 1000)
        n = next_cron_ms("0 0 29 2 *", ref)
        dt = datetime.datetime.fromtimestamp(n / 1000, tz=datetime.timezone.utc)
        assert dt.month == 2
        assert dt.day == 29
        assert dt.year == 2024

    def test_year_boundary(self):
        """Dec 31 23:59 → next fire at Jan 1 00:00 next year."""
        ref = int(datetime.datetime(2024, 12, 31, 23, 59, 30, tzinfo=datetime.timezone.utc).timestamp() * 1000)
        n = next_cron_ms("0 0 1 1 *", ref)  # Jan 1 at midnight
        dt = datetime.datetime.fromtimestamp(n / 1000, tz=datetime.timezone.utc)
        assert dt.year == 2025
        assert dt.month == 1
        assert dt.day == 1

    def test_month_end_wraparound(self):
        """April 30 → next fire should be May 31 (not non-existent April 31)."""
        ref = int(datetime.datetime(2024, 4, 30, 12, 0, tzinfo=datetime.timezone.utc).timestamp() * 1000)
        n = next_cron_ms("0 12 31 * *", ref)  # 31st of every month at noon
        dt = datetime.datetime.fromtimestamp(n / 1000, tz=datetime.timezone.utc)
        assert dt.day == 31
        assert dt.month == 5  # May has 31 days

    def test_every_minute_fires_within_60_seconds(self):
        """'* * * * *' must always return a time within the next 60 seconds."""
        from pyInfra.clock import now_ms
        n = next_cron_ms("* * * * *", now_ms())
        from pyInfra.clock import now_ms as now2
        assert 0 < n - now_ms() <= 60_000

    def test_cron_never_returns_past_time(self):
        """next_cron_ms must always return a time strictly after after_ms."""
        import random
        base = int(datetime.datetime(2024, 6, 15, 10, 30, tzinfo=datetime.timezone.utc).timestamp() * 1000)
        for expr in ["* * * * *", "0 * * * *", "0 0 * * *", "0 0 1 * *", "*/5 * * * *"]:
            n = next_cron_ms(expr, base)
            assert n > base, f"Expression {expr!r} returned time <= after_ms"

    def test_step_syntax(self):
        """*/15 must fire at 0, 15, 30, 45 minutes."""
        ref = int(datetime.datetime(2024, 1, 1, 10, 0, 0, tzinfo=datetime.timezone.utc).timestamp() * 1000)
        times = []
        t = ref
        for _ in range(4):
            t = next_cron_ms("*/15 * * * *", t)
            dt = datetime.datetime.fromtimestamp(t / 1000, tz=datetime.timezone.utc)
            times.append(dt.minute)
        assert times == [15, 30, 45, 0]


class TestRateLimitEdgeCases:

    def test_sliding_window_resets_after_window_expires(self, tmp_path):
        """After window elapses, counter should reset — new requests allowed."""
        from pyInfra.clock import now_ms
        with Infra(str(tmp_path / "db")) as infra:
            # Fill up the limit
            for _ in range(10):
                infra.rate_limits.check_sliding("ns", "k", limit=10, window=60_000)
            blocked = infra.rate_limits.check_sliding("ns", "k", limit=10, window=60_000)
            assert blocked is False

            # Simulate time passing — use now param far in the future
            future = now_ms() + 120_000  # 2 minutes later
            allowed = infra.rate_limits.check_sliding(
                "ns", "k", limit=10, window=60_000, now=future
            )
            assert allowed is True, "After window expires, requests should be allowed again"

    def test_fixed_window_exact_boundary(self, tmp_path):
        """Exactly at limit must block; one below must allow."""
        with Infra(str(tmp_path / "db")) as infra:
            for _ in range(5):
                ok = infra.rate_limits.check("ns", "k", limit=5, window=60_000)
                assert ok is True
            over = infra.rate_limits.check("ns", "k", limit=5, window=60_000)
            assert over is False


class TestWebhookEdgeCases:

    def test_webhook_send_deduplication_same_event(self, tmp_path):
        """Sending the same event twice to the same endpoint must produce
        two outbox items (webhooks are not deduplicated by event type —
        each send is intentional). Verify count is correct."""
        with Infra(str(tmp_path / "db")) as infra:
            infra.webhooks.register("owner", "https://a.com/hook", events=["e"])
            c1 = infra.webhooks.send("e", {"n": 1}, owner_id="owner")
            c2 = infra.webhooks.send("e", {"n": 2}, owner_id="owner")
            assert c1 == 1
            assert c2 == 1
            # Both items should be in outbox (different payloads)
            items = [i for i in infra.outbox.list(status="pending") if i.kind == "__webhook__"]
            assert len(items) == 2

    def test_webhook_signature_verifiable(self, tmp_path):
        """The HMAC signature on a sent webhook must be verifiable with the endpoint secret."""
        import hashlib, hmac, json
        with Infra(str(tmp_path / "db")) as infra:
            ep = infra.webhooks.register("owner", "https://a.com/hook",
                                          events=["order.created"],
                                          secret="test_secret_key")
            infra.webhooks.send("order.created", {"order_id": "123"}, owner_id="owner")

            items = [i for i in infra.outbox.list(status="pending") if i.kind == "__webhook__"]
            assert len(items) == 1
            item = items[0]
            headers = item.payload["headers"]
            sig = headers["X-Webhook-Signature"]
            body = item.payload["body"]

            # Verify signature
            expected = "sha256=" + hmac.new(
                "test_secret_key".encode(),
                body.encode() if isinstance(body, str) else body,
                hashlib.sha256
            ).hexdigest()
            assert hmac.compare_digest(sig, expected), "Webhook signature must be verifiable"

    def test_webhook_only_sends_to_enabled_endpoints(self, tmp_path):
        """Disabled endpoints must never receive events."""
        with Infra(str(tmp_path / "db")) as infra:
            ep1 = infra.webhooks.register("o", "https://a.com", events=["e"])
            ep2 = infra.webhooks.register("o", "https://b.com", events=["e"])
            infra.webhooks.disable(ep2["id"])
            count = infra.webhooks.send("e", {}, owner_id="o")
            assert count == 1


class TestAPIKeyEdgeCases:

    def test_expired_key_rejected(self, tmp_path):
        """An expired API key must return None from validate()."""
        from pyInfra.clock import now_ms
        with Infra(str(tmp_path / "db")) as infra:
            past = now_ms() - 1000  # expired 1 second ago
            result = infra.apikeys.create("t1", expires_at=past)
            assert infra.apikeys.validate(result["key"]) is None

    def test_key_not_in_list_response(self, tmp_path):
        """Raw key and key_hash must never appear in list() or get() responses."""
        with Infra(str(tmp_path / "db")) as infra:
            infra.apikeys.create("t1", name="k1")
            for key_record in infra.apikeys.list("t1"):
                assert "key" not in key_record
                assert "key_hash" not in key_record
            k = infra.apikeys.list("t1")[0]
            detail = infra.apikeys.get(k["id"])
            assert "key" not in detail
            assert "key_hash" not in detail

    def test_rotate_old_key_immediately_invalid(self, tmp_path):
        """After rotate(), the old key must be immediately invalid."""
        with Infra(str(tmp_path / "db")) as infra:
            original = infra.apikeys.create("t1")
            rotated = infra.apikeys.rotate(original["id"])
            assert infra.apikeys.validate(original["key"]) is None
            assert infra.apikeys.validate(rotated["key"]) is not None


class TestSessionEdgeCases:

    def test_expired_session_returns_none(self, tmp_path):
        """Sessions past their TTL must return None."""
        from pyInfra.clock import now_ms
        with Infra(str(tmp_path / "db")) as infra:
            # Create session that's already expired
            # We do this by creating a normal session then checking with a future time
            # Since sessions.get() uses now_ms() internally, we test via direct SQL
            tok = infra.sessions.create("user1", ttl=0.001)  # 1ms TTL
            import time; time.sleep(0.01)
            result = infra.sessions.get(tok)
            assert result is None, "Expired session must return None"

    def test_delete_user_removes_all_sessions(self, tmp_path):
        """delete_user() must remove every session for that user."""
        with Infra(str(tmp_path / "db")) as infra:
            toks = [infra.sessions.create("user1") for _ in range(5)]
            infra.sessions.create("user2")  # different user, must survive
            count = infra.sessions.delete_user("user1")
            assert count == 5
            for tok in toks:
                assert infra.sessions.get(tok) is None
            assert infra.sessions.count_active() == 1  # user2 survives


class TestProgressEdgeCases:

    def test_percent_none_when_total_unknown(self, tmp_path):
        """percent must be None when total is not set."""
        with Infra(str(tmp_path / "db")) as infra:
            infra.progress.start("t1")  # no total
            p = infra.progress.get("t1")
            assert p["percent"] is None

    def test_increment_beyond_total(self, tmp_path):
        """increment= past total must not wrap or error."""
        with Infra(str(tmp_path / "db")) as infra:
            infra.progress.start("t1", total=100)
            infra.progress.update("t1", increment=150)
            p = infra.progress.get("t1")
            assert p["current"] == 150
            # percent can exceed 100 — that's the caller's problem
            assert p["percent"] == 150.0

    def test_concurrent_progress_updates(self, tmp_path):
        """Multiple threads updating same task — no corruption."""
        import threading
        with Infra(str(tmp_path / "db")) as infra:
            infra.progress.start("job", total=10_000)
            errors = []
            def worker():
                try:
                    for _ in range(100):
                        infra.progress.update("job", increment=1)
                except Exception as e:
                    errors.append(e)
            threads = [threading.Thread(target=worker) for _ in range(10)]
            for t in threads: t.start()
            for t in threads: t.join()
            assert not errors
            p = infra.progress.get("job")
            assert p["current"] == 1000  # 10 threads × 100 increments
