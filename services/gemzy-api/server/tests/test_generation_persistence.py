"""Durable generation jobs: write-through persistence, restore and re-dispatch."""

from __future__ import annotations

import asyncio
import copy
from datetime import datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server import generation_state, generation_store, generations
from server.generation_state import reset_jobs
from server.schemas import CreateGenerationResponse, GenerationResultPayload, UserState


class FakeStore:
    """In-memory stand-in for the generation_jobs table and request bucket."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.requests: dict[str, dict[str, Any]] = {}
        self.fail_writes = False

    def upsert_job_row(self, **kwargs: Any) -> None:
        if self.fail_writes:
            raise RuntimeError("database unavailable")
        self.rows[kwargs["job_id"]] = {
            "id": kwargs["job_id"],
            "user_id": kwargs["user_id"],
            "job_type": kwargs["job_type"],
            "status": kwargs["status"],
            "dispatch_attempt": kwargs["dispatch_attempt"],
            "snapshot": copy.deepcopy(kwargs["snapshot"]),
            "created_at": kwargs["created_at"].isoformat(),
            "updated_at": kwargs["updated_at"].isoformat(),
        }

    def load_job_row(self, job_id: str) -> dict[str, Any] | None:
        row = self.rows.get(job_id)
        return copy.deepcopy(row) if row else None

    def list_job_rows_for_user(self, user_id: str, *, since: datetime, limit: int):
        rows = [
            copy.deepcopy(row)
            for row in self.rows.values()
            if row["user_id"] == user_id and datetime.fromisoformat(row["created_at"]) >= since
        ]
        rows.sort(key=lambda row: row["created_at"], reverse=True)
        return rows[:limit]

    def list_stale_active_job_ids(self, *, updated_before: datetime, limit: int = 50):
        return [
            row["id"]
            for row in self.rows.values()
            if row["status"] in {"queued", "in_progress"}
            and datetime.fromisoformat(row["updated_at"]) < updated_before
        ][:limit]

    def delete_job_row(self, job_id: str) -> None:
        self.rows.pop(job_id, None)

    def claim_redispatch(self, job_id: str, expected_attempt: int) -> bool:
        row = self.rows.get(job_id)
        if (
            row is None
            or row["dispatch_attempt"] != expected_attempt
            or row["status"] not in {"queued", "in_progress"}
        ):
            return False
        row["dispatch_attempt"] = expected_attempt + 1
        row["status"] = "queued"
        return True

    def save_request_payload(self, job_id: str, payload: dict[str, Any]) -> str:
        path = f"generation-requests/{job_id}.json"
        self.requests[path] = copy.deepcopy(payload)
        return path

    def load_request_payload(self, path: str) -> dict[str, Any] | None:
        payload = self.requests.get(path)
        return copy.deepcopy(payload) if payload else None


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> FakeStore:
    fake = FakeStore()
    monkeypatch.setenv("GENERATION_JOB_PERSISTENCE", "true")
    for name in (
        "upsert_job_row",
        "load_job_row",
        "list_job_rows_for_user",
        "list_stale_active_job_ids",
        "delete_job_row",
        "claim_redispatch",
        "save_request_payload",
        "load_request_payload",
    ):
        monkeypatch.setattr(generation_store, name, getattr(fake, name))
    reset_jobs()
    yield fake
    reset_jobs()


def _simulate_restart() -> None:
    """Drop all in-memory jobs, as a process restart would."""

    reset_jobs()


def _stale(job: generation_state.GenerationJob, seconds: int = 3600) -> None:
    job.updated_at = datetime.utcnow() - timedelta(seconds=seconds)
    generation_state.save_job(job)


def _dispatchable_job(store: FakeStore, job_id: str = "job-1", *, attempt: int = 1):
    job = generation_state.create_job(job_id, "user-1", 2, reserved_credit_cost=10, credit_cost_per_look=5)
    job.dispatch_url = "https://worker.example/generate"
    job.dispatch_attempt = attempt
    job.request_ref = store.save_request_payload(
        job_id,
        {"job": {"id": job_id, "callbackUrl": "old", "looks": 2}, "request": {"looks": 2}},
    )
    generation_state.mark_started(job)
    return job


@pytest.fixture
def event_client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    app = FastAPI()
    app.include_router(generations.router)
    user = UserState(id="user-1", name="U", plan="Pro", credits=20)
    app.dependency_overrides[generations.get_current_user] = lambda: user
    app.dependency_overrides[generations.get_optional_current_user] = lambda: user
    monkeypatch.setenv("GENERATION_SHARED_SECRET", "")
    monkeypatch.setattr(generations, "_persist_generation_result", lambda job, result: result)
    monkeypatch.setattr(generations, "_publish_generation_completed_notification", lambda job: None)
    monkeypatch.setattr(generations, "_publish_generation_failed_notification", lambda job: None)
    return TestClient(app)


# ---------------------------------------------------------------------------
# Write-through and restore
# ---------------------------------------------------------------------------


def test_job_survives_restart_with_state_and_results(store: FakeStore) -> None:
    job = generation_state.create_job(
        "job-1", "user-1", 2, style={"task_type": "on-model"}, reserved_credit_cost=10
    )
    generation_state.mark_started(job)
    generation_state.add_result(
        job,
        GenerationResultPayload(url="https://cdn.example/1.png", base64="AAAA", storagePath="u/1.png"),
    )

    _simulate_restart()
    restored = generation_state.get_job("job-1")

    assert restored is not None and restored is not job
    assert restored.status == "in_progress"
    assert restored.completed_looks == 1
    assert restored.reserved_credit_cost == 10
    assert restored.style == {"task_type": "on-model"}
    assert [r.url for r in restored.results] == ["https://cdn.example/1.png"]
    # Inline image data is not stored when a stored copy exists.
    assert restored.results[0].base64 is None
    assert restored.created_at == job.created_at
    # Restored once, then served from memory.
    assert generation_state.get_job("job-1") is restored


def test_job_list_includes_jobs_from_before_restart(store: FakeStore) -> None:
    generation_state.create_job("old-job", "user-1", 1)
    _simulate_restart()
    generation_state.create_job("new-job", "user-1", 1)
    generation_state.create_job("other-user", "user-2", 1)

    jobs = generation_state.list_jobs_for_user(
        "user-1", since=datetime.utcnow() - timedelta(days=1), limit=10
    )

    assert {job.id for job in jobs} == {"old-job", "new-job"}


def test_delete_removes_persisted_row(store: FakeStore) -> None:
    generation_state.create_job("job-1", "user-1", 1)
    generation_state.delete_job("job-1")
    _simulate_restart()

    assert generation_state.get_job("job-1") is None


def test_database_failure_never_breaks_job_tracking(store: FakeStore) -> None:
    store.fail_writes = True

    job = generation_state.create_job("job-1", "user-1", 1)
    generation_state.mark_completed(job)

    assert generation_state.get_job("job-1").status == "completed"


def test_persistence_off_keeps_memory_only_behaviour(
    store: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GENERATION_JOB_PERSISTENCE", "false")
    generation_state.create_job("job-1", "user-1", 1)

    assert store.rows == {}
    _simulate_restart()
    assert generation_state.get_job("job-1") is None


def test_worker_events_after_restart_complete_the_job(
    store: FakeStore, event_client: TestClient
) -> None:
    job = generation_state.create_job("job-1", "user-1", 1)
    generation_state.mark_started(job)
    _simulate_restart()

    result = event_client.post(
        "/generations/job-1/events",
        json={"type": "result", "result": {"url": "https://cdn.example/1.png"}, "completedLooks": 1},
    )

    assert result.status_code == 200
    assert result.json()["status"] == "completed"
    assert store.rows["job-1"]["status"] == "completed"


# ---------------------------------------------------------------------------
# Stale recovery and re-dispatch
# ---------------------------------------------------------------------------


@pytest.fixture
def forwarded(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    calls: list[tuple[str, dict[str, Any]]] = []

    async def fake_forward(url: str, payload: dict[str, Any]) -> CreateGenerationResponse:
        calls.append((url, payload))
        return CreateGenerationResponse(id=payload["job"]["id"], status="queued")

    monkeypatch.setenv("GENERATION_CALLBACK_URL", "https://api.example")
    monkeypatch.setattr(generations, "_forward_generation_request", fake_forward)
    return calls


def test_silent_job_is_redispatched_once_with_new_attempt(
    store: FakeStore, forwarded: list
) -> None:
    job = _dispatchable_job(store)
    _stale(job)
    _simulate_restart()

    handled = asyncio.run(generations.sweep_stale_generations())

    assert handled == 1
    assert len(forwarded) == 1
    url, payload = forwarded[0]
    assert url == "https://worker.example/generate"
    assert payload["job"]["callbackUrl"] == "https://api.example/generations/job-1/events?attempt=2"
    restored = generation_state.get_job("job-1")
    assert restored.status == "queued"
    assert restored.dispatch_attempt == 2
    assert store.rows["job-1"]["dispatch_attempt"] == 2

    # Not stale any more, so a second sweep does nothing.
    asyncio.run(generations.sweep_stale_generations())
    assert len(forwarded) == 1


def test_events_from_superseded_attempt_are_ignored(
    store: FakeStore, forwarded: list, event_client: TestClient
) -> None:
    job = _dispatchable_job(store)
    _stale(job)
    asyncio.run(generations.sweep_stale_generations())

    late = event_client.post(
        "/generations/job-1/events",
        json={"type": "failed", "error": "old worker died"},
    )
    assert late.status_code == 200
    assert generation_state.get_job("job-1").status == "queued"

    current = event_client.post(
        "/generations/job-1/events?attempt=2",
        json={"type": "result", "result": {"url": "https://cdn.example/1.png"}, "completedLooks": 1},
    )
    assert current.status_code == 200
    assert generation_state.get_job("job-1").completed_looks == 1


def test_job_without_attempts_left_fails_and_refunds(
    store: FakeStore, forwarded: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    refunded: list[str] = []
    monkeypatch.setattr(
        generations, "_refund_unfinished_reserved_credits", lambda job: refunded.append(job.id) or 7
    )
    monkeypatch.setattr(generations, "_publish_generation_failed_notification", lambda job: None)
    job = _dispatchable_job(store, attempt=2)
    _stale(job)

    asyncio.run(generations.sweep_stale_generations())

    assert forwarded == []
    assert generation_state.get_job("job-1").status == "failed"
    assert refunded == ["job-1"]
    assert store.rows["job-1"]["status"] == "failed"


def test_partially_delivered_job_is_not_redispatched(
    store: FakeStore, forwarded: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(generations, "_refund_unfinished_reserved_credits", lambda job: None)
    monkeypatch.setattr(generations, "_publish_generation_failed_notification", lambda job: None)
    job = _dispatchable_job(store)
    generation_state.add_result(job, GenerationResultPayload(url="https://cdn.example/1.png"))
    _stale(job)

    asyncio.run(generations.sweep_stale_generations())

    assert forwarded == []
    assert generation_state.get_job("job-1").status == "failed"


def test_lost_claim_neither_dispatches_nor_fails(store: FakeStore, forwarded: list) -> None:
    job = _dispatchable_job(store)
    _stale(job)
    # Another instance re-dispatched it already.
    store.rows["job-1"]["dispatch_attempt"] = 2

    asyncio.run(generations._recover_stale_generation(job))

    assert forwarded == []
    reloaded = generation_state.get_job("job-1")
    assert reloaded.status != "failed"
    assert reloaded.dispatch_attempt == 2


def test_failed_redispatch_keeps_job_active_until_attempts_run_out(
    store: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def failing_forward(url: str, payload: dict[str, Any]):
        raise RuntimeError("worker unreachable")

    monkeypatch.setenv("GENERATION_CALLBACK_URL", "https://api.example")
    monkeypatch.setattr(generations, "_forward_generation_request", failing_forward)
    job = _dispatchable_job(store)
    _stale(job)

    asyncio.run(generations._recover_stale_generation(job))

    assert job.status == "queued"
    assert job.dispatch_attempt == 2
    assert not generations._can_redispatch(job)


def test_create_generation_stores_dispatch_request(
    store: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = generation_state.create_job("job-1", "user-1", 1)

    generations._store_dispatch_request(job, "https://worker.example/generate", {"job": {"id": "job-1"}})

    assert job.dispatch_url == "https://worker.example/generate"
    assert job.request_ref == "generation-requests/job-1.json"
    assert store.rows["job-1"]["snapshot"]["request_ref"] == "generation-requests/job-1.json"
