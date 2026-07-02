"""Tests for webhooks, apikeys, progress, tenants domains."""
from __future__ import annotations
import pytest

try:
    from helpers import temp_folder
except ImportError:
    from tests.helpers import temp_folder

from pyInfra import Infra


class TestWebhooks:
    def test_register_and_list(self, tmp_path):
        with Infra(str(tmp_path / "w.db")) as infra:
            ep = infra.webhooks.register("owner1", "https://example.com/hook",
                                          events=["invoice.paid"])
            assert ep["id"]
            assert ep["secret"]
            eps = infra.webhooks.endpoints("owner1")
            assert len(eps) == 1
            assert eps[0]["url"] == "https://example.com/hook"

    def test_send_enqueues_outbox_items(self, tmp_path):
        with Infra(str(tmp_path / "w.db")) as infra:
            infra.webhooks.register("owner1", "https://a.com/hook", events=["order.created"])
            infra.webhooks.register("owner1", "https://b.com/hook", events=["order.created"])
            infra.webhooks.register("owner1", "https://c.com/hook", events=["other.event"])
            count = infra.webhooks.send("order.created", {"order_id": "123"}, owner_id="owner1")
            assert count == 2  # only a and b subscribed to order.created

    def test_send_wildcard_subscription(self, tmp_path):
        with Infra(str(tmp_path / "w.db")) as infra:
            infra.webhooks.register("owner1", "https://a.com/hook")  # no events = all
            count = infra.webhooks.send("anything.happened", {"x": 1}, owner_id="owner1")
            assert count == 1

    def test_unregister(self, tmp_path):
        with Infra(str(tmp_path / "w.db")) as infra:
            ep = infra.webhooks.register("owner1", "https://a.com/hook")
            assert infra.webhooks.unregister(ep["id"]) is True
            assert infra.webhooks.endpoints("owner1") == []

    def test_disable_endpoint_skips_delivery(self, tmp_path):
        with Infra(str(tmp_path / "w.db")) as infra:
            ep = infra.webhooks.register("owner1", "https://a.com/hook", events=["e"])
            infra.webhooks.disable(ep["id"])
            count = infra.webhooks.send("e", {}, owner_id="owner1")
            assert count == 0

    def test_signature_present_in_outbox(self, tmp_path):
        with Infra(str(tmp_path / "w.db")) as infra:
            infra.webhooks.register("owner1", "https://a.com/hook", events=["e"])
            infra.webhooks.send("e", {"data": "x"}, owner_id="owner1")
            items = infra.outbox.list(status="pending")
            assert any(i.kind == "__webhook__" for i in items)


class TestAPIKeys:
    def test_create_and_validate(self, tmp_path):
        with Infra(str(tmp_path / "k.db")) as infra:
            result = infra.apikeys.create("tenant1", name="prod key",
                                           scopes=["read", "write"])
            raw_key = result["key"]
            assert raw_key.startswith("pyinfra_")
            validated = infra.apikeys.validate(raw_key)
            assert validated is not None
            assert validated["owner_id"] == "tenant1"
            assert "read" in validated["scopes"]

    def test_invalid_key_returns_none(self, tmp_path):
        with Infra(str(tmp_path / "k.db")) as infra:
            assert infra.apikeys.validate("pyinfra_notavalidkey") is None

    def test_revoke(self, tmp_path):
        with Infra(str(tmp_path / "k.db")) as infra:
            result = infra.apikeys.create("tenant1")
            infra.apikeys.revoke(result["id"])
            assert infra.apikeys.validate(result["key"]) is None

    def test_raw_key_not_in_list(self, tmp_path):
        with Infra(str(tmp_path / "k.db")) as infra:
            infra.apikeys.create("tenant1", name="key1")
            keys = infra.apikeys.list("tenant1")
            assert len(keys) == 1
            assert "key" not in keys[0]  # raw secret never returned in list
            assert "key_hash" not in keys[0]

    def test_rotate(self, tmp_path):
        with Infra(str(tmp_path / "k.db")) as infra:
            original = infra.apikeys.create("tenant1")
            rotated = infra.apikeys.rotate(original["id"])
            assert infra.apikeys.validate(original["key"]) is None  # old key dead
            assert infra.apikeys.validate(rotated["key"]) is not None  # new key works


class TestProgress:
    def test_start_and_get(self, tmp_path):
        with Infra(str(tmp_path / "p.db")) as infra:
            infra.progress.start("job_1", total=100, label="Import CSV")
            p = infra.progress.get("job_1")
            assert p["status"] == "running"
            assert p["total"] == 100
            assert p["current"] == 0
            assert p["percent"] == 0.0

    def test_update_current(self, tmp_path):
        with Infra(str(tmp_path / "p.db")) as infra:
            infra.progress.start("job_1", total=200)
            infra.progress.update("job_1", current=50, message="halfway-ish")
            p = infra.progress.get("job_1")
            assert p["current"] == 50
            assert p["percent"] == 25.0
            assert p["message"] == "halfway-ish"

    def test_update_increment(self, tmp_path):
        with Infra(str(tmp_path / "p.db")) as infra:
            infra.progress.start("job_1", total=100)
            infra.progress.update("job_1", increment=30)
            infra.progress.update("job_1", increment=20)
            assert infra.progress.get("job_1")["current"] == 50

    def test_complete(self, tmp_path):
        with Infra(str(tmp_path / "p.db")) as infra:
            infra.progress.start("job_1", total=100)
            infra.progress.update("job_1", current=100)
            infra.progress.complete("job_1")
            p = infra.progress.get("job_1")
            assert p["status"] == "done"
            assert p["percent"] == 100.0

    def test_fail(self, tmp_path):
        with Infra(str(tmp_path / "p.db")) as infra:
            infra.progress.start("job_1", total=100)
            infra.progress.fail("job_1", "Database connection lost")
            p = infra.progress.get("job_1")
            assert p["status"] == "failed"
            assert "Database" in p["message"]


class TestTenants:
    def test_create_and_get(self, tmp_path):
        with Infra(str(tmp_path / "t.db")) as infra:
            t = infra.tenants.create("acme", name="Acme Corp", plan="pro")
            assert t["tenant_id"] == "acme"
            assert t["status"] == "active"
            assert infra.tenants.get("acme")["name"] == "Acme Corp"

    def test_duplicate_raises(self, tmp_path):
        with Infra(str(tmp_path / "t.db")) as infra:
            infra.tenants.create("acme")
            with pytest.raises(ValueError):
                infra.tenants.create("acme")

    def test_suspend_and_activate(self, tmp_path):
        with Infra(str(tmp_path / "t.db")) as infra:
            infra.tenants.create("acme")
            infra.tenants.suspend("acme")
            assert infra.tenants.get("acme")["status"] == "suspended"
            infra.tenants.activate("acme")
            assert infra.tenants.get("acme")["status"] == "active"

    def test_list_filter_by_status(self, tmp_path):
        with Infra(str(tmp_path / "t.db")) as infra:
            infra.tenants.create("a")
            infra.tenants.create("b")
            infra.tenants.suspend("b")
            active = infra.tenants.list(status="active")
            assert len(active) == 1
            assert active[0]["tenant_id"] == "a"

    def test_export(self, tmp_path):
        with Infra(str(tmp_path / "t.db")) as infra:
            infra.tenants.create("acme", plan="pro")
            infra.apikeys.create("acme", name="prod")
            infra.webhooks.register("acme", "https://acme.com/hook")
            infra.kv.set("tenant:acme", "setting", "dark_mode", durability="strict")
            export = infra.tenants.export("acme")
            assert export["tenant"]["tenant_id"] == "acme"
            assert len(export["api_keys"]) == 1
            assert len(export["webhook_endpoints"]) == 1
            assert export["kv"].get("setting") == "dark_mode"

    def test_delete_with_purge(self, tmp_path):
        with Infra(str(tmp_path / "t.db")) as infra:
            infra.tenants.create("acme")
            infra.apikeys.create("acme", name="k1")
            infra.webhooks.register("acme", "https://acme.com/hook")
            infra.tenants.delete("acme", purge_data=True)
            assert infra.tenants.get("acme") is None
            assert infra.apikeys.list("acme") == []
            assert infra.webhooks.endpoints("acme") == []
