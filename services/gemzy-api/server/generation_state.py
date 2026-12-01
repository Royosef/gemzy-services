"""Tracking for generation jobs and their progress.

Jobs are kept in process memory for fast access and, when
``GENERATION_JOB_PERSISTENCE`` is on, written through to ``generation_jobs`` so
they survive restarts and deploys. A job missing from memory is reloaded from
the database on demand. Persistence is best effort: a database failure is
logged and the in-memory behaviour continues unchanged.
"""

from __future__ import annotations

import json
import logging

from .analytics import record_generation

from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from threading import Lock, RLock
from typing import Any, Dict, List, Optional

from . import generation_store
from .schemas import GenerationResultPayload

logger = logging.getLogger(__name__)


@dataclass
class GenerationJob:
    """Mutable state for a generation job lifecycle."""

    id: str
    user_id: str
    total_looks: int
    status: str = "queued"
    completed_looks: int = 0
    progress: float = 0.0
    results: List[GenerationResultPayload] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    model_id: str | None = None
    model_name: str | None = None
    style: Dict[str, str] | None = None
    aspect: str | None = None
    dims: dict[str, int] | None = None
    quality: str | None = None
    unsaved_collection_id: str | None = None
    job_type: str = "generation"
    edit_source: dict[str, Any] | None = None
    edit_instructions: list[dict[str, Any]] = field(default_factory=list)
    edit_credit_cost: int | None = None
    edit_trial_applied: bool = False
    edit_mode_trial_edits_remaining: int | None = None
    reserved_credit_cost: int = 0
    refunded_credit_cost: int = 0
    credit_cost_per_look: int = 0
    created_at: datetime = field(default_factory=datetime.utcnow)
    updated_at: datetime = field(default_factory=datetime.utcnow)
    analytics_started_recorded: bool = False
    analytics_terminal_pending: bool = False
    analytics_terminal_recorded: bool = False
    analytics_context: dict[str, Any] = field(default_factory=dict)
    # Durable dispatch bookkeeping (see generation_store and the recovery code
    # in generations.py).
    dispatch_attempt: int = 1
    dispatch_url: str | None = None
    request_ref: str | None = None
    lifecycle_lock: RLock = field(default_factory=RLock, repr=False, compare=False)
    persist_lock: Lock = field(default_factory=Lock, repr=False, compare=False)

    def touch(self) -> None:
        self.updated_at = datetime.utcnow()


_JOBS: Dict[str, GenerationJob] = {}
_LOCK = RLock()
_TERMINAL_LISTENERS: list = []


def register_terminal_listener(listener) -> None:
    """Call ``listener(job)`` after a job is marked completed or failed.

    Listeners must be idempotent (terminal marks can repeat) and must not
    raise; failures are logged and never affect the job itself.
    """

    if listener not in _TERMINAL_LISTENERS:
        _TERMINAL_LISTENERS.append(listener)


def _notify_terminal(job: "GenerationJob") -> None:
    for listener in list(_TERMINAL_LISTENERS):
        try:
            listener(job)
        except Exception:
            logger.exception("Terminal listener failed for job %s", job.id)

_NON_PERSISTED_FIELDS = {"lifecycle_lock", "persist_lock", "results", "created_at", "updated_at"}


def _result_snapshot(result: GenerationResultPayload) -> dict[str, Any]:
    data = result.model_dump()
    # Inline images are only kept when there is no stored copy to fall back on.
    if data.get("url") or data.get("storagePath"):
        data["base64"] = None
    return data


def _to_naive_utc(value: Any) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _snapshot(job: GenerationJob) -> dict[str, Any]:
    with _LOCK:
        data = {
            f.name: getattr(job, f.name)
            for f in fields(GenerationJob)
            if f.name not in _NON_PERSISTED_FIELDS
        }
        data["results"] = [_result_snapshot(result) for result in job.results]
        data["errors"] = list(job.errors)
    # Round-trip through JSON so the snapshot is always JSONB-safe.
    return json.loads(json.dumps(data, default=str))


def _job_from_row(row: dict[str, Any]) -> GenerationJob:
    snapshot = dict(row.get("snapshot") or {})
    known = {f.name for f in fields(GenerationJob)} - _NON_PERSISTED_FIELDS
    kwargs = {key: value for key, value in snapshot.items() if key in known}
    kwargs["id"] = row.get("id") or snapshot.get("id")
    kwargs["user_id"] = row.get("user_id") or snapshot.get("user_id")
    kwargs["dispatch_attempt"] = int(
        row.get("dispatch_attempt") or snapshot.get("dispatch_attempt") or 1
    )
    job = GenerationJob(**kwargs)
    job.results = [
        GenerationResultPayload(**item)
        for item in snapshot.get("results") or []
        if isinstance(item, dict)
    ]
    job.created_at = _to_naive_utc(row.get("created_at") or snapshot.get("created_at"))
    job.updated_at = _to_naive_utc(row.get("updated_at") or snapshot.get("updated_at"))
    return job


def save_job(job: GenerationJob) -> None:
    """Write the job's current state through to the database (best effort)."""

    if not generation_store.persistence_enabled():
        return
    # Per-job lock: the snapshot is taken and written in order, so a slower
    # older write can never overwrite a newer state.
    with job.persist_lock:
        try:
            generation_store.upsert_job_row(
                job_id=job.id,
                user_id=job.user_id,
                job_type=job.job_type,
                status=job.status,
                dispatch_attempt=job.dispatch_attempt,
                snapshot=_snapshot(job),
                created_at=job.created_at,
                updated_at=job.updated_at,
            )
        except Exception:
            logger.exception("Failed to persist generation job %s", job.id)


def _cache(job: GenerationJob) -> GenerationJob:
    with _LOCK:
        return _JOBS.setdefault(job.id, job)


def create_job(
    job_id: str,
    user_id: str,
    total_looks: int,
    *,
    model_id: str | None = None,
    model_name: str | None = None,
    style: Dict[str, str] | None = None,
    aspect: str | None = None,
    dims: dict[str, int] | None = None,
    quality: str | None = None,
    unsaved_collection_id: str | None = None,
    job_type: str = "generation",
    edit_source: dict[str, Any] | None = None,
    edit_instructions: list[dict[str, Any]] | None = None,
    edit_credit_cost: int | None = None,
    edit_trial_applied: bool = False,
    edit_mode_trial_edits_remaining: int | None = None,
    reserved_credit_cost: int = 0,
    credit_cost_per_look: int = 0,
    analytics_context: dict[str, Any] | None = None,
) -> GenerationJob:
    job = GenerationJob(
        analytics_context=analytics_context or {},
        id=job_id,
        user_id=user_id,
        total_looks=total_looks,
        model_id=model_id,
        model_name=model_name,
        style=style,
        aspect=aspect,
        dims=dims,
        quality=quality,
        unsaved_collection_id=unsaved_collection_id,
        job_type=job_type,
        edit_source=edit_source,
        edit_instructions=edit_instructions or [],
        edit_credit_cost=edit_credit_cost,
        edit_trial_applied=edit_trial_applied,
        edit_mode_trial_edits_remaining=edit_mode_trial_edits_remaining,
        reserved_credit_cost=reserved_credit_cost,
        credit_cost_per_look=credit_cost_per_look,
    )
    with _LOCK:
        _JOBS[job_id] = job
    _record_analytics(job, persist=False)
    save_job(job)
    return job


def _analytics_flags(job) -> tuple[bool, bool, bool]:
    return (
        job.analytics_started_recorded,
        job.analytics_terminal_pending,
        job.analytics_terminal_recorded,
    )


def _record_analytics(job, terminal=False, strict=False, persist=True):
    before = _analytics_flags(job)
    try:
        _record_analytics_events(job, terminal=terminal, strict=strict)
    finally:
        # Persist the flags so a job restored after a restart does not send its
        # analytics events twice.
        if persist and _analytics_flags(job) != before:
            save_job(job)


def _record_analytics_events(job, terminal=False, strict=False):
    if job.job_type == "batch":  # consumer funnel analytics only
        return
    if terminal:
        job.analytics_terminal_pending = True
    if (terminal and job.analytics_terminal_recorded) or (not terminal and job.analytics_started_recorded):
        return
    try:
        if terminal and not job.analytics_started_recorded:
            record_generation(job)
            job.analytics_started_recorded = True
        record_generation(job, terminal=terminal)
        if terminal:
            job.analytics_terminal_recorded = True
        else:
            job.analytics_started_recorded = True
    except Exception:
        logging.getLogger(__name__).exception("Failed to enqueue generation analytics for %s", job.id)
        if strict:
            raise


def retry_generation_analytics():
    with _LOCK:
        jobs = list(_JOBS.values())
    for job in jobs:
        # Only retry terminal snapshots requested after refunds/settlement.
        _record_analytics(job, terminal=job.analytics_terminal_pending)


def get_job(job_id: str) -> Optional[GenerationJob]:
    with _LOCK:
        job = _JOBS.get(job_id)
    if job is not None or not generation_store.persistence_enabled():
        return job
    try:
        row = generation_store.load_job_row(job_id)
    except Exception:
        logger.exception("Failed to load generation job %s", job_id)
        return None
    if row is None:
        return None
    try:
        return _cache(_job_from_row(row))
    except Exception:
        logger.exception("Failed to restore generation job %s", job_id)
        return None



def list_jobs_for_user(user_id: str, *, since: datetime, limit: int) -> List[GenerationJob]:
    """The user's jobs created after ``since``, newest first.

    With persistence on, this includes jobs from before the last restart. Without it, only jobs
    held in this process's memory are listed.
    """

    with _LOCK:
        jobs = {
            job.id: job
            for job in _JOBS.values()
            if job.user_id == user_id and job.created_at >= since
        }
    if generation_store.persistence_enabled():
        try:
            rows = generation_store.list_job_rows_for_user(user_id, since=since, limit=limit)
        except Exception:
            logger.exception("Failed to list persisted generation jobs for %s", user_id)
            rows = []
        for row in rows:
            if row.get("id") in jobs:
                continue
            try:
                restored = _cache(_job_from_row(row))
            except Exception:
                logger.exception("Failed to restore generation job %s", row.get("id"))
                continue
            jobs[restored.id] = restored
    ordered = sorted(jobs.values(), key=lambda job: job.created_at, reverse=True)
    return ordered[:limit]

def delete_job(job_id: str) -> bool:
    with _LOCK:
        removed = _JOBS.pop(job_id, None) is not None
    if generation_store.persistence_enabled():
        try:
            generation_store.delete_job_row(job_id)
        except Exception:
            logger.exception("Failed to delete persisted generation job %s", job_id)
    return removed


def to_response(job: GenerationJob, *, strict_analytics: bool = False) -> dict:
    if job.status in {"completed", "failed"}:
        _record_analytics(job, terminal=True, strict=strict_analytics)
    payload = {
        "id": job.id,
        "status": job.status,
        "progress": job.progress,
        "results": [result.model_dump() for result in job.results],
        "totalLooks": job.total_looks,
        "completedLooks": job.completed_looks,
        "errors": job.errors,
    }
    if job.job_type != "generation":
        payload.update(
            {
                "jobType": job.job_type,
                "editSource": job.edit_source,
                "editInstructions": job.edit_instructions,
                "editCreditCost": job.edit_credit_cost,
                "editTrialApplied": job.edit_trial_applied,
                "editModeTrialEditsRemaining": job.edit_mode_trial_edits_remaining,
            }
        )
    return payload


def mark_started(job: GenerationJob) -> None:
    with _LOCK:
        if job.status in {"completed", "failed"}:
            return
        job.status = "in_progress"
        job.touch()
    save_job(job)


def add_result(job: GenerationJob, result: GenerationResultPayload) -> None:
    with _LOCK:
        if job.status == "failed" or len(job.results) >= job.total_looks:
            job.touch()
            return
        job.results.append(result)
        job.completed_looks = min(job.total_looks, len(job.results))
        if job.total_looks:
            job.progress = min(1.0, job.completed_looks / job.total_looks)
        job.touch()
    save_job(job)


def update_progress(job: GenerationJob, progress: float, completed: Optional[int] = None) -> None:
    with _LOCK:
        if job.status in {"completed", "failed"}:
            return
        job.progress = max(0.0, min(1.0, progress))
        if completed is not None:
            job.completed_looks = min(job.total_looks, max(job.completed_looks, completed))
        job.touch()
    save_job(job)


def mark_completed(job: GenerationJob) -> None:
    with _LOCK:
        if job.status == "failed":
            return
        job.status = "completed"
        job.progress = 1.0
        job.completed_looks = max(job.completed_looks, job.total_looks)
        job.touch()
    save_job(job)
    _notify_terminal(job)


def mark_failed(job: GenerationJob, error: str | None = None) -> None:
    with _LOCK:
        job.status = "failed"
        if error:
            job.errors.append(error)
        job.touch()
    save_job(job)
    _notify_terminal(job)


def evict_job(job_id: str) -> None:
    """Drop a job from the in-memory cache only (it stays in the database)."""

    with _LOCK:
        _JOBS.pop(job_id, None)


def reset_jobs() -> None:
    with _LOCK:
        _JOBS.clear()
