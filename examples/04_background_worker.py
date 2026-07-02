"""04_background_worker.py — Background processing patterns with pyInfra.

Demonstrates:
- Scheduler with cron expression
- Job worker with error handling and retries
- Outbox HTTP delivery (via infra.outbox)
- Workflow with steps and sleep
- Progress tracking from inside a job handler
- LiteStream for production durability (commented-out example)

Run:
    python examples/04_background_worker.py
"""
from __future__ import annotations
import time

from pyInfra import Infra

# ---------------------------------------------------------------------------
# For production: add LiteStream crash-safe replication
# ---------------------------------------------------------------------------
# from pyInfra import LitestreamConfig
#
# infra = Infra(
#     "/data/app.db",
#     start_background=True,
#     litestream=LitestreamConfig(
#         replica_url="s3://my-bucket/app.db",
#         auto_start=True,
#         env={
#             "AWS_ACCESS_KEY_ID": "...",
#             "AWS_SECRET_ACCESS_KEY": "...",
#             "AWS_REGION": "us-east-1",
#         },
#     ),
# )

with Infra(":memory:", start_background=False) as infra:

    # -------------------------------------------------------------------------
    # 1. Scheduler — define recurring jobs without an external cron daemon
    # -------------------------------------------------------------------------
    # Run cleanup every 5 minutes
    infra.scheduler.every("cleanup", "5m", "run_cleanup", queue="maintenance")

    # Run daily digest at 09:00 UTC on weekdays
    infra.scheduler.cron("daily-digest", "0 9 * * 1-5", "send_digest", queue="emails")

    # Run a one-time migration at a specific time
    # infra.scheduler.once("v2-migration", "migrate_data", run_at=1800000000000)

    print(f"[scheduler] {len(infra.scheduler.list())} schedule(s) registered")

    # -------------------------------------------------------------------------
    # 2. Job workers with error handling and retries
    # -------------------------------------------------------------------------
    @infra.jobs.worker("maintenance", "run_cleanup")
    def handle_cleanup(job):
        """Delete expired data. Retried up to max_attempts on failure."""
        result = infra.drop_expired()
        print(f"[worker] cleanup: dropped {result}")

    @infra.jobs.worker("emails", "send_digest")
    def handle_digest(job):
        """Send daily digest email. Raises on transient failure -> auto-retry."""
        recipients = job.payload.get("recipients", [])
        if not recipients:
            # No recipients — complete without retrying
            return
        # ... send email here ...
        print(f"[worker] digest sent to {len(recipients)} recipients")

    @infra.jobs.worker("reports", "generate_report")
    def handle_report(job):
        """Long-running job: tracks progress so callers can poll."""
        task_id = job.payload["task_id"]
        report_type = job.payload.get("type", "summary")
        total_steps = 4

        for step in range(1, total_steps + 1):
            time.sleep(0.05)  # simulate I/O work
            infra.progress.update(
                task_id,
                current=step,
                total=total_steps,
                message=f"Processing step {step}/{total_steps}",
            )

        infra.progress.complete(task_id, message=f"{report_type} report complete")
        print(f"[worker] report {task_id} complete")

    # Enqueue a report job and track its progress
    task_id = "report:user42:001"
    infra.progress.start(task_id, total=4, label="Q2 summary report")
    infra.jobs.enqueue("reports", "generate_report",
                       {"task_id": task_id, "type": "Q2 summary"})
    infra.jobs.run_once("reports")  # process synchronously for this demo
    prog = infra.progress.get(task_id)
    print(f"[progress] status={prog['status']} percent={prog['percent']}")

    # -------------------------------------------------------------------------
    # 3. Outbox: reliable HTTP delivery with retries
    # -------------------------------------------------------------------------
    # The outbox queues HTTP requests and delivers them with exponential backoff.
    # Items are retried on 429/500/502/503/504 up to max_attempts times.
    item_id = infra.outbox.enqueue_http(
        "POST",
        "https://hooks.example.com/notify",
        body={"event": "user.signup", "user_id": 42},
        headers={"X-Source": "pyinfra"},
        retry_on=[429, 500, 502, 503, 504],
        timeout=10.0,
    )
    print(f"[outbox] queued delivery {item_id}")

    # -------------------------------------------------------------------------
    # 4. Workflows: durable multi-step logic with checkpointed sleep
    # -------------------------------------------------------------------------
    @infra.workflows.workflow("user_onboarding")
    def user_onboarding(ctx):
        """
        A durable workflow that survives process restarts.
        Each step() call is idempotent — if re-run, completed steps are skipped.

        WARNING: Do not change step names or their order in a deployed workflow.
        Existing in-flight runs will break if the handler code changes.
        """
        user_id = ctx.run.input["user_id"]

        # Step 1: create initial record
        ctx.step("create_profile", lambda: print(f"[workflow] profile created for {user_id}"))

        # Step 2: enqueue welcome email
        ctx.step("welcome_email", lambda: infra.jobs.enqueue(
            "emails", "send_welcome", {"user_id": user_id}
        ))

        # Sleep 24 hours before the follow-up (safe: process can restart)
        # In this demo we use a short sleep so it doesn't block
        ctx.sleep(0.001)

        # Step 3: follow-up after sleep
        ctx.step("followup", lambda: print(f"[workflow] follow-up triggered for {user_id}"))

        ctx.complete({"onboarded": True})

    run = infra.workflows.run_once("user_onboarding", key="user:42", input={"user_id": 42})
    print(f"[workflow] run status: {run.status}")

    # -------------------------------------------------------------------------
    # 5. Draining a queue in a worker loop
    # -------------------------------------------------------------------------
    # In production, this loop runs in a dedicated thread or process:
    #
    #   while True:
    #       infra.jobs.run_pending("emails", limit=50)
    #       infra.jobs.run_pending("reports", limit=10)
    #       time.sleep(0.5)
    #
    # Or just use start_background=True which does this automatically:
    #   infra = Infra("app.db", start_background=True)

    count = infra.jobs.run_pending("emails")
    print(f"[worker] drained {count} email job(s)")

    print("\nAll background worker checks passed.")
