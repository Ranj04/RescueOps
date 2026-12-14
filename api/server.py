"""FastAPI backend for RescueOps — progressive autonomy, request/response.

Run from the repo root:
    uvicorn api.server:app --reload

All API routes live under the /api prefix so a single service can serve both the
JSON API and the built React frontend (mounted at / from frontend/dist). The same
frontend code works in dev (vite proxies /api -> here) and in production (same
origin), so deploying is one container with one URL and no CORS.

API endpoints (all prefixed /api):
    GET  /api/health                -> liveness probe
    GET  /api/incidents             -> list selectable incidents (no ground_truth)
    POST /api/runs                  -> run to approval; safe actions auto-execute.
                                       Returns a RunResult: status="resolved" when
                                       there were no risky actions (fully autonomous),
                                       or status="awaiting_approval" with pending risky.
    POST /api/runs/{run_id}/approve -> resume: execute approved risky actions, then
                                       verification..postmortem; returns resolved RunResult.
    GET  /api/runs/{run_id}         -> fetch the current RunResult for a run_id.
    GET  /api/eval                  -> latest persisted eval summary (or null)
    POST /api/eval                  -> run evaluate_all() over all 5 incidents, return summary

Run-state (the RunResult) is held in memory keyed by run_id. The audit trail still
persists to SQLite via pipeline's per-stage logging, so a server restart loses
in-flight runs but never the recorded history.
"""
from __future__ import annotations

import math
import os
import threading
import time
from collections import deque
from pathlib import Path
from typing import Dict, Literal, Optional

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

import incidents
from evaluation import evaluate_all, get_latest_eval
from llm_client import LLMConfigurationError
from pipeline import resume_after_approval, run_until_approval
from schemas import ApprovalDecision, RunResult

app = FastAPI(title="RescueOps API", version="1.0")
api = APIRouter(prefix="/api")

_MAX_BODY_BYTES = 16 * 1024


class _BodySizeLimit:
    """Reject API request bodies over _MAX_BODY_BYTES before they are parsed.

    The body is buffered up to the cap and replayed to the app, so chunked
    requests without Content-Length are capped too.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith("/api"):
            await self.app(scope, receive, send)
            return
        for name, value in scope["headers"]:
            if name == b"content-length" and (
                not value.isdigit()
                or len(value) > 10
                or int(value) > _MAX_BODY_BYTES
            ):
                await self._reject(send)
                return
        chunks, size, more = [], 0, True
        while more:
            message = await receive()
            if message["type"] != "http.request":
                break
            chunks.append(message.get("body", b""))
            size += len(chunks[-1])
            if size > _MAX_BODY_BYTES:
                await self._reject(send)
                return
            more = message.get("more_body", False)
        body, replayed = b"".join(chunks), False

        async def replay():
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": body, "more_body": False}

        await self.app(scope, replay, send)

    @staticmethod
    async def _reject(send) -> None:
        payload = b'{"detail":"Request body too large"}'
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(payload)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": payload})


app.add_middleware(_BodySizeLimit)

# Added after the body cap so CORS is the outer layer and 413s carry CORS headers.
_CORS_ORIGINS = [
    origin.strip()
    for origin in os.environ.get("RESCUEOPS_CORS_ORIGINS", "").split(",")
    if origin.strip()
]
if _CORS_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_CORS_ORIGINS,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )


def _positive_env_int(name: str, default: int) -> int:
    return max(1, int(os.environ.get(name, str(default))))


class _SlidingWindowRateLimiter:
    """Atomic per-client and global sliding-window limits."""

    def __init__(
        self,
        per_client_limit: int,
        per_client_window: float,
        global_limit: int,
        global_window: float,
    ) -> None:
        self.per_client_limit = per_client_limit
        self.per_client_window = per_client_window
        self.global_limit = global_limit
        self.global_window = global_window
        self._client_events: dict[str, deque[float]] = {}
        self._global_events: deque[float] = deque()
        self._lock = threading.Lock()

    @staticmethod
    def _prune(events: deque[float], window: float, now: float) -> None:
        while events and events[0] <= now - window:
            events.popleft()

    def check(self, client: str) -> int | None:
        """Record an allowed request, or return the Retry-After seconds."""
        now = time.monotonic()
        with self._lock:
            if len(self._client_events) > 1024:
                self._drop_idle_clients(now)
            client_events = self._client_events.get(client, deque())
            self._prune(client_events, self.per_client_window, now)
            self._prune(self._global_events, self.global_window, now)

            retry_after = 0
            if len(client_events) >= self.per_client_limit:
                retry_after = max(
                    retry_after,
                    math.ceil(client_events[0] + self.per_client_window - now),
                )
            if len(self._global_events) >= self.global_limit:
                retry_after = max(
                    retry_after,
                    math.ceil(self._global_events[0] + self.global_window - now),
                )
            if retry_after:
                return max(1, retry_after)

            client_events.append(now)
            self._client_events[client] = client_events
            self._global_events.append(now)
            return None

    def _drop_idle_clients(self, now: float) -> None:
        """Forget clients with no requests inside the window (bounds memory)."""
        for client in list(self._client_events):
            events = self._client_events[client]
            self._prune(events, self.per_client_window, now)
            if not events:
                del self._client_events[client]

    def clear(self) -> None:
        with self._lock:
            self._client_events.clear()
            self._global_events.clear()


_RUN_RATE_LIMITER = _SlidingWindowRateLimiter(
    per_client_limit=_positive_env_int("RESCUEOPS_RUNS_PER_MINUTE", 5),
    per_client_window=60,
    global_limit=_positive_env_int("RESCUEOPS_RUNS_PER_HOUR_GLOBAL", 60),
    global_window=3600,
)
_EVAL_RATE_LIMITER = _SlidingWindowRateLimiter(
    per_client_limit=_positive_env_int("RESCUEOPS_EVALS_PER_HOUR", 1),
    per_client_window=3600,
    global_limit=_positive_env_int("RESCUEOPS_EVALS_PER_HOUR_GLOBAL", 2),
    global_window=3600,
)

_RUN_SLOTS = threading.BoundedSemaphore(
    _positive_env_int("RESCUEOPS_MAX_CONCURRENT_RUNS", 2)
)
_EVAL_SLOTS = threading.BoundedSemaphore(1)

# In-memory run-state, keyed by run_id. A single dict holds the RunResult through
# its whole lifecycle (awaiting_approval -> resolved). Audit history persists
# separately in SQLite, so a restart loses in-flight runs but never the history.
_RUNS: Dict[str, RunResult] = {}
_RUNS_LOCK = threading.Lock()
_MAX_STORED_RUNS = _positive_env_int("RESCUEOPS_MAX_STORED_RUNS", 200)
# Run ids whose approval is being applied, so one pending decision runs once.
_APPROVING: set[str] = set()


def _client_host(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _enforce_rate_limit(
    limiter: _SlidingWindowRateLimiter, request: Request, detail: str
) -> None:
    retry_after = limiter.check(_client_host(request))
    if retry_after is not None:
        raise HTTPException(
            status_code=429,
            detail=detail,
            headers={"Retry-After": str(retry_after)},
        )


def _get_run(run_id: str) -> RunResult | None:
    with _RUNS_LOCK:
        return _RUNS.get(run_id)


def _store_run(result: RunResult) -> None:
    with _RUNS_LOCK:
        _RUNS[result.run_id] = result
        while len(_RUNS) > _MAX_STORED_RUNS:
            # Drop the oldest resolved run first so pending approvals survive;
            # only when every stored run is pending does the oldest one go.
            # Runs whose approval is in flight are never evicted.
            candidates = [rid for rid in _RUNS if rid not in _APPROVING]
            if not candidates:
                break
            victim = next(
                (rid for rid in candidates if _RUNS[rid].status != "awaiting_approval"),
                candidates[0],
            )
            del _RUNS[victim]


# ---------------------------------------------------------------------------
# Request bodies
# ---------------------------------------------------------------------------
class ChaosConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    disable_sources: list[Literal["logs", "metrics", "deploys"]] = Field(
        default_factory=list, max_length=3
    )
    break_primary_model: bool = False


class RunRequest(BaseModel):
    incident_id: str = Field(max_length=64)
    chaos_config: Optional[ChaosConfig] = None


class ApproveRequest(BaseModel):
    approved: bool
    approver: str = Field(default="human-ui", max_length=64)
    note: str = Field(default="", max_length=2000)


class IncidentSummary(BaseModel):
    id: str
    title: str = ""
    alert: str = ""


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
@api.get("/health")
def health() -> dict:
    return {"status": "ok"}


@api.get("/incidents", response_model=list[IncidentSummary])
def list_incidents() -> list[IncidentSummary]:
    """Selectable incidents for the picker. Never exposes ground_truth."""
    return [
        IncidentSummary(
            id=inc["id"], title=inc.get("title", ""), alert=inc.get("alert", "")
        )
        for inc in incidents.load_incidents()
    ]


@api.post("/runs", response_model=RunResult)
def start_run(req: RunRequest, request: Request) -> RunResult:
    """Run to approval: triage -> diagnosis -> remediation, auto-executing safe
    actions. Returns a resolved RunResult when there were no risky actions (fully
    autonomous), or status="awaiting_approval" with the pending risky actions held
    in memory so the HTTP request never blocks on a human."""
    try:
        incidents.get_incident(req.incident_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Unknown incident: {req.incident_id}")

    _enforce_rate_limit(
        _RUN_RATE_LIMITER, request, "Run request rate limit exceeded"
    )
    if not _RUN_SLOTS.acquire(blocking=False):
        raise HTTPException(status_code=429, detail="Pipeline concurrency limit reached")
    chaos_config = req.chaos_config.model_dump() if req.chaos_config else None
    try:
        result = run_until_approval(req.incident_id, chaos_config)
    except LLMConfigurationError:
        raise HTTPException(status_code=503, detail="Model gateway not configured")
    finally:
        _RUN_SLOTS.release()
    _store_run(result)
    return result


@api.post("/runs/{run_id}/approve", response_model=RunResult)
def approve_run(run_id: str, req: ApproveRequest, request: Request) -> RunResult:
    """Apply the human decision on the pending risky actions, then run
    verification -> postmortem and return the resolved RunResult."""
    result = _get_run(run_id)
    if result is None:
        raise HTTPException(status_code=404, detail=f"Unknown or expired run: {run_id}")
    _enforce_rate_limit(
        _RUN_RATE_LIMITER, request, "Run request rate limit exceeded"
    )
    if result.status != "awaiting_approval":
        # Already resolved (e.g. the autonomous path) — nothing to approve.
        return result

    with _RUNS_LOCK:
        if run_id in _APPROVING:
            raise HTTPException(status_code=409, detail="Approval already in progress")
        current = _RUNS.get(run_id)
        if current is None:
            raise HTTPException(
                status_code=404, detail=f"Unknown or expired run: {run_id}"
            )
        if current.status != "awaiting_approval":
            # Another request resolved it after our first read.
            return current
        _APPROVING.add(run_id)
    try:
        if not _RUN_SLOTS.acquire(blocking=False):
            raise HTTPException(
                status_code=429, detail="Pipeline concurrency limit reached"
            )
        decision = ApprovalDecision(
            approved=req.approved, approver=req.approver, note=req.note
        )
        try:
            resolved = resume_after_approval(current, decision)
        except LLMConfigurationError:
            raise HTTPException(status_code=503, detail="Model gateway not configured")
        finally:
            _RUN_SLOTS.release()
        _store_run(resolved)
        return resolved
    finally:
        with _RUNS_LOCK:
            _APPROVING.discard(run_id)


@api.get("/runs/{run_id}", response_model=RunResult)
def get_run_result(run_id: str) -> RunResult:
    """Fetch the current RunResult for a run_id (awaiting_approval or resolved)."""
    result = _get_run(run_id)
    if result is None:
        raise HTTPException(status_code=404, detail=f"Unknown or expired run: {run_id}")
    return result


@api.get("/eval")
def latest_eval() -> dict | None:
    """Most recently persisted eval summary, or null if never run."""
    return get_latest_eval()


@api.post("/eval")
def run_eval(request: Request) -> dict:
    """Run evaluate_all() over all 5 incidents, persist, and return the summary.
    Slow (full pipeline per incident) — the UI should show a spinner."""
    _enforce_rate_limit(
        _EVAL_RATE_LIMITER, request, "Evaluation rate limit exceeded"
    )
    if not _EVAL_SLOTS.acquire(blocking=False):
        raise HTTPException(status_code=429, detail="Evaluation already in progress")
    try:
        return evaluate_all()
    except LLMConfigurationError:
        raise HTTPException(status_code=503, detail="Model gateway not configured")
    finally:
        _EVAL_SLOTS.release()


# Register API routes BEFORE the catch-all static mount so /api/* always wins.
app.include_router(api)

# Serve the built React app at / in production (single-service deploy). In dev
# this dir may be absent or stale — the vite dev server serves the UI instead.
_DIST = Path(__file__).resolve().parent.parent / "frontend" / "dist"
if _DIST.is_dir():
    app.mount("/", StaticFiles(directory=_DIST, html=True), name="frontend")
