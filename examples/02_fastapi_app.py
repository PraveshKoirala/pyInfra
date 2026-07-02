"""02_fastapi_app.py — Realistic FastAPI application using pyInfra.

pip install fastapi uvicorn
Run: uvicorn examples.02_fastapi_app:app --reload

This example shows:
- AsyncInfra usage with FastAPI lifespan
- Session creation on login, validation on protected routes
- Per-user rate limiting
- Feature flag check
- Background job enqueue
- Progress polling for long-running jobs
"""
from __future__ import annotations

# pip install fastapi uvicorn
import asyncio
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Header, Request, Response

from pyInfra import AsyncInfra

# ---------------------------------------------------------------------------
# App startup / shutdown
# ---------------------------------------------------------------------------

infra: AsyncInfra


@asynccontextmanager
async def lifespan(app: FastAPI):
    global infra
    infra = AsyncInfra("app.db", start_background=True)

    # Register job workers synchronously before the async loop starts
    @infra.sync.jobs.worker("emails", "send_welcome")
    def _send_welcome(job):
        user_id = job.payload["user_id"]
        # ... send the actual email here ...
        print(f"[worker] welcome email sent to user {user_id}")

    @infra.sync.jobs.worker("reports", "generate_report")
    def _generate_report(job):
        task_id = job.payload["task_id"]
        import time
        for i in range(1, 6):
            time.sleep(0.1)  # simulate work
            # Update progress from inside the worker
            infra.sync.progress.update(task_id, current=i, total=5,
                                       message=f"Step {i}/5")
        infra.sync.progress.complete(task_id, message="Report ready")

    yield

    await asyncio.to_thread(infra.sync.close)


app = FastAPI(lifespan=lifespan)


# ---------------------------------------------------------------------------
# Helper: extract and validate session from Authorization header
# ---------------------------------------------------------------------------

async def _require_session(authorization: str | None) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")
    token = authorization.removeprefix("Bearer ").strip()
    session = await infra.sessions.get(token)
    if session is None:
        raise HTTPException(status_code=401, detail="Session expired or invalid")
    return session


# ---------------------------------------------------------------------------
# Auth routes
# ---------------------------------------------------------------------------

@app.post("/auth/login")
async def login(body: dict[str, Any]):
    """Create a session. Returns a Bearer token."""
    user_id = body.get("user_id")
    if not user_id:
        raise HTTPException(status_code=400, detail="user_id is required")

    # Create a session with 24-hour TTL and optional metadata
    token = await infra.sessions.create(
        str(user_id),
        ttl=86400.0,
        data={"role": body.get("role", "user")},
    )
    # Enqueue welcome email on first login (idempotency_key prevents duplicates)
    await infra.jobs.enqueue(
        "emails", "send_welcome",
        {"user_id": user_id},
        idempotency_key=f"welcome:{user_id}",
    )
    return {"token": token}


@app.post("/auth/logout")
async def logout(authorization: str | None = Header(default=None)):
    session = await _require_session(authorization)
    await infra.sessions.delete(session["token"])
    return {"ok": True}


# ---------------------------------------------------------------------------
# Protected route with rate limiting and feature flags
# ---------------------------------------------------------------------------

@app.get("/api/dashboard")
async def dashboard(authorization: str | None = Header(default=None)):
    session = await _require_session(authorization)
    user_id = session["user_id"]

    # Per-user rate limit: 100 requests per minute (sliding window)
    allowed = await infra.rate_limits.check_sliding(
        "api", user_id, limit=100, window="1m"
    )
    if not allowed:
        raise HTTPException(status_code=429, detail="Rate limit exceeded")

    # Feature flag: show new UI only to users in the rollout
    show_new_ui = await infra.flags.is_enabled("new_dashboard_ui", user_id=user_id)

    return {
        "user_id": user_id,
        "show_new_ui": show_new_ui,
        "message": "Dashboard data here",
    }


# ---------------------------------------------------------------------------
# Kick off a long-running job and poll its progress
# ---------------------------------------------------------------------------

@app.post("/api/reports")
async def start_report(authorization: str | None = Header(default=None)):
    session = await _require_session(authorization)
    user_id = session["user_id"]

    task_id = f"report:{user_id}:{__import__('time').time_ns()}"

    # Start a progress tracker so the polling endpoint returns immediately
    await infra.progress.start(task_id, total=5, label=f"Report for {user_id}")

    # Enqueue the actual work
    await infra.jobs.enqueue(
        "reports", "generate_report",
        {"user_id": user_id, "task_id": task_id},
    )
    return {"task_id": task_id}


@app.get("/api/reports/{task_id}/progress")
async def report_progress(task_id: str,
                          authorization: str | None = Header(default=None)):
    await _require_session(authorization)
    task = await infra.progress.get(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")
    return task
