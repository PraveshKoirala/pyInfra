from pathlib import Path

from pyInfra import Infra


def main() -> None:
    db_path = Path(__file__).with_name("quickstart.db")

    with Infra(str(db_path)) as infra:
        infra.kv.set("settings", "theme", "dark")
        print("theme:", infra.kv.get("settings", "theme"))

        @infra.jobs.worker("emails", "send_welcome")
        def send_welcome(job):
            print("send welcome email to user", job.payload["user_id"])

        infra.jobs.enqueue("emails", "send_welcome", {"user_id": 123})
        infra.jobs.run_pending("emails")

        if infra.rate_limits.check("api", "user:123", limit=10, window="1m"):
            infra.metrics.incr("requests.total", tags={"route": "/"})

        with infra.strict():
            infra.idempotency.reserve("checkout", "req_abc")
            infra.outbox.enqueue("charge_customer", {"order_id": "order_123"})
            infra.audit.record("order.created", actor="user:123", resource="order:order_123")

        print("health:", infra.health())


if __name__ == "__main__":
    main()

