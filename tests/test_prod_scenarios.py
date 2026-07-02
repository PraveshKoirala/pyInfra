"""Production validation: end-to-end realistic SaaS scenarios."""
from __future__ import annotations
import threading
import time
import pytest

try:
    from helpers import temp_folder
except ImportError:
    from tests.helpers import temp_folder

from pyInfra import Infra


class TestSaaSOnboarding:
    """Simulate a new user signing up and using the product."""

    def test_full_user_lifecycle(self, tmp_path):
        """Create tenant → create user session → check feature flag →
        enqueue welcome email job → track progress → validate API key."""
        with Infra(str(tmp_path / "db")) as infra:
            # 1. Tenant signs up
            infra.tenants.create("acme", plan="starter")

            # 2. Create API key for tenant
            key_result = infra.apikeys.create("acme", name="backend-key",
                                               scopes=["read", "write"])
            raw_key = key_result["key"]

            # 3. Incoming request validates API key
            validated = infra.apikeys.validate(raw_key)
            assert validated is not None
            assert validated["owner_id"] == "acme"

            # 4. Check rate limit
            allowed = infra.rate_limits.check_sliding(
                "api", f"acme:{validated['id']}", limit=1000, window=60_000
            )
            assert allowed

            # 5. Feature flag check
            infra.flags.enable("onboarding_v2", rollout=1.0)
            assert infra.flags.is_enabled("onboarding_v2", "user_1")

            # 6. Create session
            token = infra.sessions.create("user_1", data={"tenant": "acme"})

            # 7. Enqueue welcome email job
            job = infra.jobs.enqueue("email", "send_welcome",
                                      {"user_id": "user_1", "tenant": "acme"})
            assert job is not None

            # 8. Track import progress
            infra.progress.start("import_acme", total=500, label="Import contacts")
            infra.progress.update("import_acme", current=250)
            p = infra.progress.get("import_acme")
            assert p["percent"] == 50.0

            # 9. Register webhook
            infra.webhooks.register("acme", "https://acme.com/hook",
                                     events=["contact.imported"])
            count = infra.webhooks.send("contact.imported",
                                         {"contact_id": "c1"}, owner_id="acme")
            assert count == 1

            # 10. GDPR export
            export = infra.tenants.export("acme")
            assert export["tenant"]["plan"] == "starter"
            assert len(export["api_keys"]) == 1
            assert len(export["webhook_endpoints"]) == 1


class TestJobPipelineReliability:
    """Jobs must be processed exactly once even under concurrent workers."""

    def test_jobs_processed_exactly_once(self, tmp_path):
        """Enqueue 100 jobs, run with 4 concurrent workers — each job processed once."""
        with Infra(str(tmp_path / "db")) as infra:
            processed = []
            lock = threading.Lock()

            @infra.jobs.worker("q", "task")
            def handle(job):
                with lock:
                    processed.append(job.payload["n"])

            # Enqueue 100 jobs
            for i in range(100):
                infra.jobs.enqueue("q", "task", {"n": i})

            # Run with 4 concurrent workers
            def run_worker():
                for _ in range(50):
                    infra.jobs.run_pending(queue="q")

            threads = [threading.Thread(target=run_worker) for _ in range(4)]
            for t in threads: t.start()
            for t in threads: t.join()

            # Each job processed exactly once
            assert sorted(processed) == list(range(100)), \
                f"Expected 100 unique jobs, got {len(processed)} with {len(set(processed))} unique"


class TestTenantIsolation:
    """Data from one tenant must never be visible to another."""

    def test_kv_namespace_isolation(self, tmp_path):
        """KV writes under tenant:a namespace must not appear under tenant:b."""
        with Infra(str(tmp_path / "db")) as infra:
            infra.kv.set("tenant:a", "setting", "a_value", durability="strict")
            infra.kv.set("tenant:b", "setting", "b_value", durability="strict")
            assert infra.kv.get("tenant:a", "setting") == "a_value"
            assert infra.kv.get("tenant:b", "setting") == "b_value"

    def test_apikey_isolation(self, tmp_path):
        """API keys from tenant A must not appear in tenant B's list."""
        with Infra(str(tmp_path / "db")) as infra:
            infra.apikeys.create("tenant_a", name="key_a")
            infra.apikeys.create("tenant_b", name="key_b")
            a_keys = infra.apikeys.list("tenant_a")
            b_keys = infra.apikeys.list("tenant_b")
            assert all(k["owner_id"] == "tenant_a" for k in a_keys)
            assert all(k["owner_id"] == "tenant_b" for k in b_keys)
            assert len(a_keys) == 1 and len(b_keys) == 1

    def test_webhook_isolation(self, tmp_path):
        """Webhooks registered by tenant A must not receive tenant B's events."""
        with Infra(str(tmp_path / "db")) as infra:
            infra.webhooks.register("a", "https://a.com/hook", events=["e"])
            infra.webhooks.register("b", "https://b.com/hook", events=["e"])
            # Send to owner_id="a" only
            count = infra.webhooks.send("e", {}, owner_id="a")
            assert count == 1
            items = [i for i in infra.outbox.list(status="pending")
                     if i.kind == "__webhook__"]
            assert len(items) == 1
            assert "a.com" in items[0].payload["url"]
