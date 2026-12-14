import threading

import pytest
from fastapi.testclient import TestClient

from api import server
from llm_client import LLMConfigurationError
from schemas import (
    DiagnosisReport,
    RemediationAction,
    RemediationPlan,
    RunResult,
    TriageReport,
)


client = TestClient(server.app)
INCIDENT_ID = "INC-001-checkout-db-pool"


def _run_result(run_id: str = "run-1", status: str = "awaiting_approval") -> RunResult:
    action = RemediationAction(
        action="Restart the unhealthy worker",
        rationale="Restore service",
        destructive=True,
    )
    return RunResult(
        run_id=run_id,
        incident_id=INCIDENT_ID,
        status=status,
        triage=TriageReport(
            severity="SEV-1",
            customer_facing=True,
            summary="Checkout is unavailable",
            route_to="Diagnosis",
            reason="Customer-facing outage",
        ),
        diagnosis=DiagnosisReport(
            root_cause="Database connections are exhausted",
            cited_evidence=["db_pool.available=0"],
            confidence=1.0,
            reasoning="The pool has no available connections",
        ),
        remediation=RemediationPlan(safe=[], risky=[action]),
    )


@pytest.fixture(autouse=True)
def _reset_server_state():
    server._RUN_RATE_LIMITER.clear()
    server._EVAL_RATE_LIMITER.clear()
    with server._RUNS_LOCK:
        server._RUNS.clear()
    yield
    server._RUN_RATE_LIMITER.clear()
    server._EVAL_RATE_LIMITER.clear()
    with server._RUNS_LOCK:
        server._RUNS.clear()


def test_health() -> None:
    response = client.get("/api/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_incidents_never_expose_ground_truth() -> None:
    response = client.get("/api/incidents")

    assert response.status_code == 200
    assert response.json()
    assert all("ground_truth" not in incident for incident in response.json())


def test_unknown_incident_returns_404(monkeypatch) -> None:
    called = False

    def fake_run(*args, **kwargs):
        nonlocal called
        called = True

    monkeypatch.setattr(server, "run_until_approval", fake_run)

    response = client.post("/api/runs", json={"incident_id": "INC-UNKNOWN"})

    assert response.status_code == 404
    assert called is False


@pytest.mark.parametrize(
    "chaos_config",
    [
        {"disable_sources": "logs"},
        {"disable_sources": ["traces"]},
        {"disable_sources": [], "surprise": True},
    ],
)
def test_invalid_chaos_config_returns_422(chaos_config) -> None:
    response = client.post(
        "/api/runs",
        json={"incident_id": INCIDENT_ID, "chaos_config": chaos_config},
    )

    assert response.status_code == 422


def test_oversize_approval_note_returns_422() -> None:
    response = client.post(
        "/api/runs/run-1/approve",
        json={"approved": True, "approver": "human-ui", "note": "x" * 2001},
    )

    assert response.status_code == 422


def test_unknown_run_approval_returns_404() -> None:
    response = client.post(
        "/api/runs/missing/approve",
        json={"approved": True, "approver": "human-ui", "note": "ok"},
    )

    assert response.status_code == 404


def test_typed_chaos_config_is_passed_to_pipeline_as_dict(monkeypatch) -> None:
    received = None

    def fake_run(incident_id, chaos_config):
        nonlocal received
        received = chaos_config
        return _run_result()

    monkeypatch.setattr(server, "run_until_approval", fake_run)

    response = client.post(
        "/api/runs",
        json={
            "incident_id": INCIDENT_ID,
            "chaos_config": {"disable_sources": ["logs"]},
        },
    )

    assert response.status_code == 200
    assert received == {"disable_sources": ["logs"], "break_primary_model": False}


def test_rate_limit_returns_429_with_retry_after(monkeypatch) -> None:
    limiter = server._SlidingWindowRateLimiter(1, 60, 10, 3600)
    monkeypatch.setattr(server, "_RUN_RATE_LIMITER", limiter)
    monkeypatch.setattr(server, "run_until_approval", lambda *args: _run_result())

    assert client.post("/api/runs", json={"incident_id": INCIDENT_ID}).status_code == 200
    response = client.post("/api/runs", json={"incident_id": INCIDENT_ID})

    assert response.status_code == 429
    assert response.headers["Retry-After"]
    assert "rate limit" in response.json()["detail"].lower()


def test_pipeline_concurrency_cap_returns_429(monkeypatch) -> None:
    occupied = threading.BoundedSemaphore(1)
    occupied.acquire()
    monkeypatch.setattr(server, "_RUN_SLOTS", occupied)
    monkeypatch.setattr(server, "run_until_approval", lambda *args: _run_result())

    response = client.post("/api/runs", json={"incident_id": INCIDENT_ID})

    assert response.status_code == 429
    assert "concurrency" in response.json()["detail"].lower()


def test_eval_concurrency_cap_returns_429(monkeypatch) -> None:
    occupied = threading.BoundedSemaphore(1)
    occupied.acquire()
    monkeypatch.setattr(server, "_EVAL_SLOTS", occupied)
    monkeypatch.setattr(server, "evaluate_all", lambda: {"ok": True})

    response = client.post("/api/eval")

    assert response.status_code == 429
    assert "progress" in response.json()["detail"].lower()


def test_start_run_configuration_error_returns_503(monkeypatch) -> None:
    def fail(*args):
        raise LLMConfigurationError("contains sensitive configuration details")

    monkeypatch.setattr(server, "run_until_approval", fail)

    response = client.post("/api/runs", json={"incident_id": INCIDENT_ID})

    assert response.status_code == 503
    assert response.json() == {"detail": "Model gateway not configured"}


def test_approve_configuration_error_returns_503(monkeypatch) -> None:
    server._store_run(_run_result())

    def fail(*args):
        raise LLMConfigurationError("contains sensitive configuration details")

    monkeypatch.setattr(server, "resume_after_approval", fail)

    response = client.post(
        "/api/runs/run-1/approve",
        json={"approved": True, "approver": "human-ui", "note": "ok"},
    )

    assert response.status_code == 503
    assert response.json() == {"detail": "Model gateway not configured"}


def test_eval_configuration_error_returns_503(monkeypatch) -> None:
    def fail():
        raise LLMConfigurationError("contains sensitive configuration details")

    monkeypatch.setattr(server, "evaluate_all", fail)

    response = client.post("/api/eval")

    assert response.status_code == 503
    assert response.json() == {"detail": "Model gateway not configured"}


def test_run_store_evicts_oldest_entry(monkeypatch) -> None:
    monkeypatch.setattr(server, "_MAX_STORED_RUNS", 2)

    server._store_run(_run_result("oldest"))
    server._store_run(_run_result("middle"))
    server._store_run(_run_result("newest"))

    with server._RUNS_LOCK:
        assert list(server._RUNS) == ["middle", "newest"]


def test_run_store_evicts_resolved_runs_before_pending(monkeypatch) -> None:
    monkeypatch.setattr(server, "_MAX_STORED_RUNS", 2)

    server._store_run(_run_result("pending-old"))
    server._store_run(_run_result("resolved", status="resolved"))
    server._store_run(_run_result("pending-new"))

    with server._RUNS_LOCK:
        assert list(server._RUNS) == ["pending-old", "pending-new"]



def test_concurrent_approval_of_same_run_is_rejected(monkeypatch):
    server._store_run(_run_result("run-dup"))
    with server._RUNS_LOCK:
        server._APPROVING.add("run-dup")
    try:
        response = client.post("/api/runs/run-dup/approve", json={"approved": True})
    finally:
        with server._RUNS_LOCK:
            server._APPROVING.discard("run-dup")
    assert response.status_code == 409


def test_rate_limiter_does_not_keep_rejected_or_idle_clients() -> None:
    limiter = server._SlidingWindowRateLimiter(
        per_client_limit=5, per_client_window=60, global_limit=1, global_window=3600
    )
    assert limiter.check("first") is None
    assert limiter.check("second") is not None
    assert list(limiter._client_events) == ["first"]

    limiter._drop_idle_clients(server.time.monotonic() + 120)
    assert limiter._client_events == {}


def test_oversized_request_body_is_rejected_before_parsing() -> None:
    response = client.post(
        "/api/runs",
        content=b'{"incident_id": "' + b"x" * (server._MAX_BODY_BYTES + 1) + b'"}',
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 413


def test_chunked_oversized_request_body_is_rejected() -> None:
    def chunks():
        for _ in range(5):
            yield b"x" * (server._MAX_BODY_BYTES // 4)

    response = client.post(
        "/api/runs", content=chunks(), headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 413


def test_run_store_never_evicts_a_run_being_approved(monkeypatch) -> None:
    monkeypatch.setattr(server, "_MAX_STORED_RUNS", 2)
    server._store_run(_run_result("approving"))
    server._store_run(_run_result("pending"))
    with server._RUNS_LOCK:
        server._APPROVING.add("approving")
    try:
        server._store_run(_run_result("newest"))
        with server._RUNS_LOCK:
            assert list(server._RUNS) == ["approving", "newest"]
    finally:
        with server._RUNS_LOCK:
            server._APPROVING.discard("approving")


def test_huge_content_length_header_is_rejected_not_crashed() -> None:
    response = client.post(
        "/api/runs",
        content=b"{}",
        headers={"Content-Type": "application/json", "Content-Length": "9" * 5000},
    )
    assert response.status_code == 413
