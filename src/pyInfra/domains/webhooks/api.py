"""Webhooks domain.

Reliable signed webhook delivery built on the outbox domain.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from typing import Any
from uuid import uuid4

from ...clock import now_ms
from ...durability import EVENTUAL, STRICT


class WebhooksDomain:
    """Register endpoints and fan-out signed webhook deliveries via the outbox."""

    default_durability = EVENTUAL

    def __init__(self, infra: Any) -> None:
        self._infra = infra
        self._endpoints: dict[str, dict] = {}
        self.load_from_sqlite()

    def register(
        self,
        owner_id: str,
        url: str,
        *,
        events: list[str] | None = None,
        secret: str | None = None,
        description: str | None = None,
    ) -> dict:
        if not owner_id:
            raise ValueError("owner_id is required.")
        if not url:
            raise ValueError("url is required.")
        if secret is None:
            secret = secrets.token_hex(32)
        timestamp = now_ms()
        ep: dict[str, Any] = {
            "id": uuid4().hex,
            "owner_id": owner_id,
            "url": url,
            "events": events,
            "secret": secret,
            "enabled": True,
            "description": description,
            "created_at": timestamp,
            "updated_at": timestamp,
        }
        with self._infra._orchestrator.command():
            self._write_endpoint(ep)
            self._endpoints[ep["id"]] = ep
        return dict(ep)

    def unregister(self, endpoint_id: str) -> bool:
        with self._infra._orchestrator.command():
            if endpoint_id not in self._endpoints:
                return False
            self._infra._store.execute(
                "DELETE FROM webhook_endpoints WHERE id = ?", (endpoint_id,)
            )
            del self._endpoints[endpoint_id]
            return True

    def enable(self, endpoint_id: str) -> bool:
        return self._set_enabled(endpoint_id, True)

    def disable(self, endpoint_id: str) -> bool:
        return self._set_enabled(endpoint_id, False)

    def _set_enabled(self, endpoint_id: str, enabled: bool) -> bool:
        with self._infra._orchestrator.command():
            ep = self._endpoints.get(endpoint_id)
            if ep is None:
                return False
            ep = dict(ep)
            ep["enabled"] = enabled
            ep["updated_at"] = now_ms()
            self._write_endpoint(ep)
            self._endpoints[endpoint_id] = ep
            return True

    def send(
        self,
        event_type: str,
        payload: dict,
        *,
        owner_id: str | None = None,
    ) -> int:
        count = 0
        with self._infra._orchestrator.command():
            for ep in list(self._endpoints.values()):
                if not ep["enabled"]:
                    continue
                if owner_id is not None and ep["owner_id"] != owner_id:
                    continue
                ep_events = ep["events"]
                if ep_events is not None and event_type not in ep_events:
                    continue
                # Build payload bytes and sign
                payload_bytes = json.dumps({
                    "event_type": event_type,
                    "endpoint_id": ep["id"],
                    "owner_id": ep["owner_id"],
                    "payload": payload,
                    "delivered_at": now_ms(),
                }).encode()
                signature = self._sign(ep["secret"], payload_bytes)
                self._infra.outbox.enqueue(
                    "__webhook__",
                    {
                        "url": ep["url"],
                        "headers": {
                            "Content-Type": "application/json",
                            "X-Webhook-Event": event_type,
                            "X-Webhook-Signature": signature,
                            "X-Webhook-Endpoint": ep["id"],
                        },
                        "body": payload_bytes.decode(),
                        "method": "POST",
                        "retry_on": [429, 500, 502, 503, 504],
                        "timeout": 30.0,
                    },
                    idempotency_key=f"wh:{ep['id']}:{event_type}:{uuid4().hex}",
                    durability=STRICT,
                )
                count += 1
        return count

    def endpoints(self, owner_id: str | None = None) -> list[dict]:
        with self._infra._orchestrator.command():
            result = []
            for ep in self._endpoints.values():
                if owner_id is not None and ep["owner_id"] != owner_id:
                    continue
                result.append(dict(ep))
            return result

    def deliveries(self, endpoint_id: str, *, limit: int = 50) -> list[dict]:
        with self._infra._orchestrator.command():
            items = self._infra.outbox.list(limit=10_000)
            result = []
            for item in items:
                payload = item.payload
                if isinstance(payload, dict) and payload.get("headers", {}).get("X-Webhook-Endpoint") == endpoint_id:
                    result.append({
                        "id": item.id,
                        "status": item.status,
                        "attempts": item.attempts,
                        "last_error": item.last_error,
                        "created_at": item.created_at,
                        "updated_at": item.updated_at,
                    })
                    if len(result) >= limit:
                        break
            return result

    def replay(self, delivery_id: str) -> bool:
        with self._infra._orchestrator.command():
            item = self._infra.outbox.get(delivery_id)
            if item is None:
                return False
            self._infra.outbox.retry(delivery_id)
            return True

    def flush(self) -> int:
        return 0

    def dirty_count(self) -> int:
        return 0

    def load_from_sqlite(self) -> None:
        rows = self._infra._store.execute(
            "SELECT id, owner_id, url, events, secret, enabled, description, created_at, updated_at FROM webhook_endpoints"
        ).fetchall()
        for row in rows:
            ep = dict(row)
            events_raw = ep.get("events")
            ep["events"] = json.loads(events_raw) if events_raw else None
            ep["enabled"] = bool(ep["enabled"])
            self._endpoints[ep["id"]] = ep

    def _sign(self, secret: str, payload_bytes: bytes) -> str:
        return "sha256=" + hmac.new(secret.encode(), payload_bytes, hashlib.sha256).hexdigest()

    def _write_endpoint(self, ep: dict) -> None:
        events_json = json.dumps(ep["events"]) if ep["events"] is not None else None
        self._infra._store.execute(
            """
            INSERT INTO webhook_endpoints(id, owner_id, url, events, secret, enabled, description, created_at, updated_at)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                owner_id=excluded.owner_id,
                url=excluded.url,
                events=excluded.events,
                secret=excluded.secret,
                enabled=excluded.enabled,
                description=excluded.description,
                updated_at=excluded.updated_at
            """,
            (
                ep["id"],
                ep["owner_id"],
                ep["url"],
                events_json,
                ep["secret"],
                1 if ep["enabled"] else 0,
                ep["description"],
                ep["created_at"],
                ep["updated_at"],
            ),
        )
