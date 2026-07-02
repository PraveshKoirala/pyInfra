"""Tenants domain.

Multi-tenancy primitives: lifecycle management, data export, GDPR delete.
"""

from __future__ import annotations

import json
from typing import Any

from ...clock import now_ms


class TenantsDomain:
    """Tenant lifecycle management with write-through to SQLite."""

    def __init__(self, infra: Any) -> None:
        self._infra = infra
        self._tenants: dict[str, dict] = {}
        self.load_from_sqlite()

    def create(
        self,
        tenant_id: str,
        *,
        name: str | None = None,
        plan: str | None = None,
        metadata: dict | None = None,
    ) -> dict:
        if not tenant_id:
            raise ValueError("tenant_id is required.")
        with self._infra._orchestrator.command():
            if tenant_id in self._tenants:
                raise ValueError(f"Tenant already exists: {tenant_id}")
            timestamp = now_ms()
            tenant = {
                "tenant_id": tenant_id,
                "name": name,
                "plan": plan,
                "status": "active",
                "metadata": metadata,
                "created_at": timestamp,
                "updated_at": timestamp,
            }
            self._write_tenant(tenant)
            self._tenants[tenant_id] = tenant
            return dict(tenant)

    def get(self, tenant_id: str) -> dict | None:
        with self._infra._orchestrator.command():
            tenant = self._tenants.get(tenant_id)
            if tenant is None:
                return None
            return dict(tenant)

    def update(
        self,
        tenant_id: str,
        *,
        name: str | None = None,
        plan: str | None = None,
        metadata: dict | None = None,
    ) -> dict:
        with self._infra._orchestrator.command():
            tenant = self._tenants.get(tenant_id)
            if tenant is None:
                raise KeyError(f"Unknown tenant: {tenant_id}")
            tenant = dict(tenant)
            if name is not None:
                tenant["name"] = name
            if plan is not None:
                tenant["plan"] = plan
            if metadata is not None:
                tenant["metadata"] = metadata
            tenant["updated_at"] = now_ms()
            self._write_tenant(tenant)
            self._tenants[tenant_id] = tenant
            return dict(tenant)

    def suspend(self, tenant_id: str) -> dict:
        return self._set_status(tenant_id, "suspended")

    def activate(self, tenant_id: str) -> dict:
        return self._set_status(tenant_id, "active")

    def _set_status(self, tenant_id: str, status: str) -> dict:
        with self._infra._orchestrator.command():
            tenant = self._tenants.get(tenant_id)
            if tenant is None:
                raise KeyError(f"Unknown tenant: {tenant_id}")
            tenant = dict(tenant)
            tenant["status"] = status
            tenant["updated_at"] = now_ms()
            self._write_tenant(tenant)
            self._tenants[tenant_id] = tenant
            return dict(tenant)

    def list(self, *, status: str | None = None, limit: int = 100) -> list[dict]:
        with self._infra._orchestrator.command():
            result = []
            for tenant in sorted(self._tenants.values(), key=lambda t: t["created_at"]):
                if status is not None and tenant["status"] != status:
                    continue
                result.append(dict(tenant))
                if len(result) >= limit:
                    break
            return result

    def delete(self, tenant_id: str, *, purge_data: bool = False) -> bool:
        with self._infra._orchestrator.command():
            if tenant_id not in self._tenants:
                return False
            if purge_data:
                # Revoke all API keys for this tenant (owner_id = tenant_id)
                keys = self._infra.apikeys.list(tenant_id)
                for k in keys:
                    self._infra.apikeys.revoke(k["id"])
                # Unregister all webhook endpoints for this tenant
                endpoints = self._infra.webhooks.endpoints(tenant_id)
                for ep in endpoints:
                    self._infra.webhooks.unregister(ep["id"])
                # Delete progress tasks with prefix tenant:{tenant_id}:
                prefix = f"tenant:{tenant_id}:"
                progress_tasks = self._infra.progress.list()
                for task in progress_tasks:
                    if task["task_id"].startswith(prefix):
                        self._infra.progress.delete(task["task_id"])
                # Clear kv namespace
                self._infra.kv.clear(f"tenant:{tenant_id}", durability="strict")
            self._infra._store.execute(
                "DELETE FROM tenants WHERE tenant_id = ?", (tenant_id,)
            )
            del self._tenants[tenant_id]
            return True

    def export(self, tenant_id: str) -> dict:
        with self._infra._orchestrator.command():
            tenant = self._tenants.get(tenant_id)
            if tenant is None:
                raise KeyError(f"Unknown tenant: {tenant_id}")
            api_keys = self._infra.apikeys.list(tenant_id)
            webhook_endpoints = self._infra.webhooks.endpoints(tenant_id)
            kv_data = self._infra.kv.list(f"tenant:{tenant_id}")
            return {
                "tenant": dict(tenant),
                "api_keys": api_keys,
                "webhook_endpoints": webhook_endpoints,
                "kv": kv_data,
            }

    def flush(self) -> int:
        return 0

    def dirty_count(self) -> int:
        return 0

    def load_from_sqlite(self) -> None:
        rows = self._infra._store.execute(
            "SELECT tenant_id, name, plan, status, metadata, serializer, created_at, updated_at FROM tenants"
        ).fetchall()
        for row in rows:
            row = dict(row)
            metadata = None
            if row.get("metadata"):
                try:
                    metadata = json.loads(row["metadata"])
                except Exception:
                    metadata = None
            tenant = {
                "tenant_id": row["tenant_id"],
                "name": row["name"],
                "plan": row["plan"],
                "status": row["status"],
                "metadata": metadata,
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
            self._tenants[row["tenant_id"]] = tenant

    def _write_tenant(self, tenant: dict) -> None:
        metadata_json = json.dumps(tenant["metadata"]) if tenant.get("metadata") is not None else None
        self._infra._store.execute(
            """
            INSERT INTO tenants(tenant_id, name, plan, status, metadata, serializer, created_at, updated_at)
            VALUES(?, ?, ?, ?, ?, NULL, ?, ?)
            ON CONFLICT(tenant_id) DO UPDATE SET
                name=excluded.name,
                plan=excluded.plan,
                status=excluded.status,
                metadata=excluded.metadata,
                updated_at=excluded.updated_at
            """,
            (
                tenant["tenant_id"],
                tenant["name"],
                tenant["plan"],
                tenant["status"],
                metadata_json,
                tenant["created_at"],
                tenant["updated_at"],
            ),
        )
