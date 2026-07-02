"""01_quickstart.py — The absolute minimum to understand pyInfra.

Run:
    python examples/01_quickstart.py
"""
from pyInfra import Infra

with Infra(":memory:") as infra:

    # -------------------------------------------------------------------------
    # KV store
    # Eventual durability: written to memory first, flushed to SQLite in the
    # background. Use for non-critical config and feature state.
    # -------------------------------------------------------------------------
    infra.kv.set("config", "app_name", "my-app")
    infra.kv.set("config", "max_retries", 3)

    # Strict durability: written directly to SQLite inside the call.
    # Use for anything you cannot afford to lose (user preferences, settings).
    infra.kv.set("user:1", "email", "alice@example.com", durability="strict")

    app_name = infra.kv.get("config", "app_name")
    assert app_name == "my-app", f"expected 'my-app', got {app_name!r}"
    print(f"[kv] app_name = {app_name!r}")

    # -------------------------------------------------------------------------
    # Jobs: enqueue work to be processed by a worker
    # -------------------------------------------------------------------------
    # Register a worker function for queue "emails", job_type "send_welcome"
    @infra.jobs.worker("emails", "send_welcome")
    def send_welcome(job):
        print(f"[job] sending welcome email to user_id={job.payload['user_id']}")
        return "sent"

    job_id = infra.jobs.enqueue("emails", "send_welcome", {"user_id": 1})
    print(f"[jobs] enqueued job {job_id}")

    # Process one job immediately using run_once (normally the background worker loop
    # calls this in a tight loop via infra.start_background())
    result = infra.jobs.run_once("emails")
    print(f"[jobs] run_once returned job {result.id if result else None}")

    # -------------------------------------------------------------------------
    # Scheduler: define recurring work without an external cron daemon
    # -------------------------------------------------------------------------
    # Fire every 5 minutes
    infra.scheduler.every("cleanup", "5m", "run_cleanup")
    # Fire at 09:00 UTC every weekday
    infra.scheduler.cron("daily-digest", "0 9 * * 1-5", "send_digest")

    schedules = infra.scheduler.list()
    print(f"[scheduler] {len(schedules)} schedule(s) defined")

    # -------------------------------------------------------------------------
    # Rate limiting: protect endpoints from abuse
    # -------------------------------------------------------------------------
    # Allow up to 10 requests per 60 seconds for this user
    # window accepts: milliseconds (int), or a string like "60s", "5m", "1h"
    for i in range(10):
        allowed = infra.rate_limits.check("api", "user:1", limit=10, window="60s")
        assert allowed, f"should be allowed on call {i+1}"

    # The 11th request is rejected
    blocked = infra.rate_limits.check("api", "user:1", limit=10, window="60s")
    assert not blocked
    print("[rate_limits] 11th request correctly blocked")

    print("\nAll quickstart checks passed.")
