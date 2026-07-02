"""03_multi_tenant_saas.py — Multi-tenant SaaS patterns with pyInfra.

Demonstrates:
- Tenant creation and lifecycle (active -> suspended -> deleted)
- API key creation for a tenant
- Per-tenant feature flags
- Webhook endpoint registration and delivery
- Tenant data export (GDPR)
- Tenant deletion with data purge
"""
from pyInfra import Infra

with Infra(":memory:") as infra:

    # -------------------------------------------------------------------------
    # Tenant lifecycle
    # -------------------------------------------------------------------------
    tenant = infra.tenants.create(
        "tenant_acme",
        name="Acme Corp",
        plan="pro",
        metadata={"region": "us-east-1", "contact": "billing@acme.example"},
    )
    print(f"[tenants] created: {tenant['tenant_id']} ({tenant['plan']} plan)")

    # Suspend a tenant (e.g. payment overdue)
    infra.tenants.suspend("tenant_acme")
    t = infra.tenants.get("tenant_acme")
    assert t["status"] == "suspended"
    print(f"[tenants] status after suspend: {t['status']}")

    # Reactivate
    infra.tenants.activate("tenant_acme")
    assert infra.tenants.get("tenant_acme")["status"] == "active"
    print("[tenants] reactivated")

    # -------------------------------------------------------------------------
    # API key management
    # -------------------------------------------------------------------------
    # Creates a key — the raw key is returned once and never stored in plaintext
    key_info = infra.apikeys.create(
        "tenant_acme",
        name="Production key",
        scopes=["read", "write"],
    )
    raw_key = key_info["key"]
    key_id = key_info["id"]
    print(f"[apikeys] created key {key_id[:8]}... (show once, then gone)")

    # Validate the key on every incoming request
    validated = infra.apikeys.validate(raw_key)
    assert validated is not None
    assert validated["owner_id"] == "tenant_acme"
    print(f"[apikeys] validated: owner={validated['owner_id']}, scopes={validated['scopes']}")

    # -------------------------------------------------------------------------
    # Per-tenant feature flags
    # -------------------------------------------------------------------------
    # Enable a flag globally
    infra.flags.enable("advanced_analytics", rollout=1.0)

    # Enable a flag only for a fraction of tenants by hashing tenant_id
    infra.flags.enable("beta_api_v2", rollout=0.5)

    is_in_beta = infra.flags.is_enabled("beta_api_v2", user_id="tenant_acme")
    print(f"[flags] tenant_acme in beta_api_v2 rollout: {is_in_beta}")

    # -------------------------------------------------------------------------
    # Webhook endpoint registration and event delivery
    # -------------------------------------------------------------------------
    endpoint = infra.webhooks.register(
        "tenant_acme",
        url="https://acme.example/hooks/pyinfra",
        events=["invoice.created", "invoice.paid"],
        description="Billing webhook for Acme",
    )
    print(f"[webhooks] registered endpoint {endpoint['id'][:8]}...")

    # Fan-out a signed webhook delivery (queued in outbox for HTTP delivery)
    delivered = infra.webhooks.send(
        "invoice.created",
        {"invoice_id": "inv_001", "amount": 9900, "currency": "usd"},
        owner_id="tenant_acme",
    )
    print(f"[webhooks] queued {delivered} delivery(s) for invoice.created")

    # -------------------------------------------------------------------------
    # Tenant data export (GDPR / portability)
    # -------------------------------------------------------------------------
    export = infra.tenants.export("tenant_acme")
    print(f"[tenants] export keys: {list(export.keys())}")
    print(f"[tenants] export api_keys count: {len(export['api_keys'])}")
    print(f"[tenants] export webhook_endpoints count: {len(export['webhook_endpoints'])}")

    # -------------------------------------------------------------------------
    # Tenant deletion with full data purge
    # -------------------------------------------------------------------------
    # purge_data=True revokes all API keys, unregisters all webhooks,
    # deletes progress tasks, and clears the tenant KV namespace
    deleted = infra.tenants.delete("tenant_acme", purge_data=True)
    assert deleted
    assert infra.tenants.get("tenant_acme") is None
    print("[tenants] tenant deleted and data purged")

    print("\nAll multi-tenant checks passed.")
