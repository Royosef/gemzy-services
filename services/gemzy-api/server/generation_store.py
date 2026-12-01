"""Durable storage for generation job state and dispatch requests.

Job state is written through to ``public.generation_jobs`` so a restart or deploy
no longer loses running jobs. The exact request forwarded to the generation
server is kept in a private bucket so a job whose worker went silent can be
re-dispatched.

Everything here is opt-in via ``GENERATION_JOB_PERSISTENCE`` and best effort:
a storage failure is logged and never fails the user's request, which keeps the
pre-persistence behaviour as the fallback.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from typing import Any

from .storage import maybe_get_bucket
from .supabase_client import get_client

logger = logging.getLogger(__name__)

TABLE = "generation_jobs"
REQUEST_PREFIX = "generation-requests"


def persistence_enabled() -> bool:
    return os.getenv("GENERATION_JOB_PERSISTENCE", "").strip().lower() in {"1", "true", "yes", "on"}


def _iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def upsert_job_row(
    *,
    job_id: str,
    user_id: str,
    job_type: str,
    status: str,
    dispatch_attempt: int,
    snapshot: dict[str, Any],
    created_at: datetime,
    updated_at: datetime,
) -> None:
    get_client().table(TABLE).upsert(
        {
            "id": job_id,
            "user_id": user_id,
            "job_type": job_type,
            "status": status,
            "dispatch_attempt": max(1, int(dispatch_attempt or 1)),
            "snapshot": snapshot,
            "created_at": _iso(created_at),
            "updated_at": _iso(updated_at),
        },
        on_conflict="id",
    ).execute()


def load_job_row(job_id: str) -> dict[str, Any] | None:
    resp = get_client().table(TABLE).select("*").eq("id", job_id).limit(1).execute()
    rows = resp.data or []
    return rows[0] if rows else None


def list_job_rows_for_user(user_id: str, *, since: datetime, limit: int) -> list[dict[str, Any]]:
    resp = (
        get_client()
        .table(TABLE)
        .select("*")
        .eq("user_id", user_id)
        .gte("created_at", _iso(since))
        .order("created_at", desc=True)
        .limit(limit)
        .execute()
    )
    return list(resp.data or [])


def list_stale_active_job_ids(*, updated_before: datetime, limit: int = 50) -> list[str]:
    resp = (
        get_client()
        .table(TABLE)
        .select("id")
        .in_("status", ["queued", "in_progress"])
        .lt("updated_at", _iso(updated_before))
        .order("updated_at")
        .limit(limit)
        .execute()
    )
    return [row["id"] for row in (resp.data or []) if row.get("id")]


def delete_job_row(job_id: str) -> None:
    get_client().table(TABLE).delete().eq("id", job_id).execute()


def claim_redispatch(job_id: str, expected_attempt: int) -> bool:
    """Atomically bump ``dispatch_attempt`` from ``expected_attempt``.

    Only one API instance (or one request racing the sweeper) wins the claim.
    """

    resp = (
        get_client()
        .table(TABLE)
        .update(
            {
                "dispatch_attempt": expected_attempt + 1,
                "status": "queued",
                "updated_at": _iso(datetime.now(timezone.utc)),
            },
            count="exact",
        )
        .eq("id", job_id)
        .eq("dispatch_attempt", expected_attempt)
        .in_("status", ["queued", "in_progress"])
        .execute()
    )
    return (resp.count or 0) == 1


# ---------------------------------------------------------------------------
# Forwarded request payloads (contain the user's uploads: private bucket only)
# ---------------------------------------------------------------------------


def _requests_bucket():
    # Never fall back to the public collections bucket: payloads carry uploads.
    name = os.getenv("GCS_GENERATION_REQUESTS_BUCKET") or os.getenv("GCS_COLLECTIONS_APP_BUCKET")
    return maybe_get_bucket(name, os.getenv("GCS_PROJECT"))


def save_request_payload(job_id: str, payload: dict[str, Any]) -> str | None:
    bucket = _requests_bucket()
    if bucket is None:
        return None
    path = f"{REQUEST_PREFIX}/{job_id}.json"
    bucket.blob(path).upload_from_string(json.dumps(payload), content_type="application/json")
    return path


def load_request_payload(path: str) -> dict[str, Any] | None:
    bucket = _requests_bucket()
    if bucket is None:
        return None
    data = bucket.blob(path).download_as_bytes()
    payload = json.loads(data)
    return payload if isinstance(payload, dict) else None


def delete_request_payload(path: str) -> None:
    bucket = _requests_bucket()
    if bucket is None:
        return
    bucket.blob(path).delete()


__all__ = [
    "claim_redispatch",
    "delete_job_row",
    "delete_request_payload",
    "list_job_rows_for_user",
    "list_stale_active_job_ids",
    "load_job_row",
    "load_request_payload",
    "persistence_enabled",
    "save_request_payload",
    "upsert_job_row",
]
