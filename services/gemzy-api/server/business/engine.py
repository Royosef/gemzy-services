"""Batch engine: dispatch slots through the existing generation pipeline,
persist results as org assets, retry technical failures, settle credits and
derive run state.

Each slot attempt is an ordinary generation job (job_type "batch") built by the
same payload code as consumer generations and returning through the same
worker callback endpoint, so the prompt engine and fidelity rules are shared.

Concurrency: at most ``organizations.max_concurrent_jobs`` in-flight slots per
org and ``BUSINESS_GLOBAL_MAX_INFLIGHT`` overall, so batches leave worker
capacity for consumer generations. Batch jobs are also sent with a lower worker
priority than consumer jobs.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from PIL import Image

from . import storage
from .core import db, first, ledger_apply, now_iso

logger = logging.getLogger(__name__)

BATCH_JOB_TYPE = "batch"
PURE_JEWELRY_MODEL = {"id": "pure-jewelry-model", "slug": "pure-jewelry", "name": "Pure Jewelry", "planTier": "Free"}
BASE_DIMS = {
    "1:1": (1080, 1080),
    "2:3": (720, 1080),
    "3:2": (1620, 1080),
    "3:4": (810, 1080),
    "4:3": (1440, 1080),
    "4:5": (864, 1080),
    "9:16": (608, 1080),
    "16:9": (1920, 1080),
}
QUALITY_SCALE = {"1080p": 1.0, "2K": 4 / 3, "4K": 2.0}
DISPATCH_STALE_SECONDS = 5 * 60
GENERATING_STALE_SECONDS = 45 * 60


def _int_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(default))))
    except ValueError:
        return default


def max_slot_attempts() -> int:
    return _int_env("BUSINESS_SLOT_MAX_ATTEMPTS", 3)


def global_max_inflight() -> int:
    return _int_env("BUSINESS_GLOBAL_MAX_INFLIGHT", 4)


def dims_for(aspect: str, quality: str) -> dict[str, int]:
    w, h = BASE_DIMS.get(aspect, (1080, 1080))
    scale = QUALITY_SCALE.get(quality, 1.0)
    return {"w": round(w * scale), "h": round(h * scale)}


def _parse(ts: Any) -> datetime:
    if not ts:
        return datetime.fromtimestamp(0, timezone.utc)
    parsed = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _cas_slot(slot_id: str, expected: dict[str, Any], changes: dict[str, Any]) -> bool:
    query = db().table("batch_slots").update({**changes, "updated_at": now_iso()}, count="exact").eq("id", slot_id)
    for col, value in expected.items():
        if isinstance(value, (list, tuple)):
            query = query.in_(col, list(value))
        elif value is None:
            query = query.is_(col, "null")
        else:
            query = query.eq(col, value)
    return bool(query.execute().count)


def load_slot(slot_id: str) -> dict | None:
    return first(db().table("batch_slots").select("*").eq("id", slot_id).limit(1).execute().data)


def load_run_row(run_id: str) -> dict | None:
    return first(db().table("batch_runs").select("*").eq("id", run_id).limit(1).execute().data)


# ---------------------------------------------------------------------------
# Prompt composition
# ---------------------------------------------------------------------------


def creative_direction(config: dict[str, Any], notes: str | None) -> str:
    """Order matters: slot requirements, then the reviewer's notes, then the
    brand look. The engine's product-fidelity rules precede all of it."""

    sections = ["SHOT REQUIREMENTS\n" + str(config.get("direction") or "").strip()]
    attrs = config.get("attributes") or {}
    facts = [f"{k.replace('_', ' ')}: {v}" for k, v in attrs.items() if v and k in {"metal", "stone", "dimensions_mm"}]
    if facts:
        sections.append("PRODUCT FACTS (from the catalog)\n" + "; ".join(facts))
    if notes:
        sections.append("REVIEWER NOTES FOR THIS RETAKE\n" + notes.strip())
    compiled = (config.get("preset") or {}).get("compiled") or {}
    look = [str(compiled.get("direction") or "").strip()]
    look.append(str((compiled.get("byCategory") or {}).get(config.get("category") or "") or "").strip())
    look_text = "\n".join(line for line in look if line)
    if look_text:
        sections.append("BRAND LOOK\n" + look_text)
    return "\n\n".join(s for s in sections if s.strip())


def creative_exclusions(config: dict[str, Any]) -> str:
    parts = [str(config.get("exclusions") or "").strip()]
    preset = config.get("preset") or {}
    parts.append(str((preset.get("compiled") or {}).get("exclusions") or "").strip())
    return ", ".join(p for p in parts if p)


MAX_SOURCE_BYTES_FOR_DISPATCH = 10 * 1024 * 1024
DISPATCH_MAX_SIDE = 2048  # generation downsizes to this anyway (generations.MAX_IMAGE_DIMENSION)


def fit_for_generation(data: bytes, mime: str | None) -> tuple[bytes, str]:
    """Shrink very large catalog originals so they pass the generation upload
    limit (~15 MB base64); smaller files are sent untouched."""

    if len(data) <= MAX_SOURCE_BYTES_FOR_DISPATCH:
        return data, mime or "image/png"
    with Image.open(io.BytesIO(data)) as img:
        img.load()
        copy = img.copy()
    copy.thumbnail((DISPATCH_MAX_SIDE, DISPATCH_MAX_SIDE), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    if copy.mode in ("RGBA", "LA", "P"):
        copy.save(out, format="PNG", optimize=True)
        return out.getvalue(), "image/png"
    copy.convert("RGB").save(out, format="JPEG", quality=95, subsampling=0)
    return out.getvalue(), "image/jpeg"


def build_generation_payload(slot: dict[str, Any], run: dict[str, Any]):
    """CreateGenerationPayload for one slot attempt (inputs from the frozen
    resolved config)."""

    from ..schemas import CreateGenerationPayload

    config = slot.get("resolved_config") or {}
    uploads = []
    items = []
    for index, source in enumerate(config.get("sources") or []):
        key = source["key"]
        if not storage.key_belongs_to_org(key, str(slot["org_id"])):
            raise RuntimeError("source outside org")
        data, mime = fit_for_generation(storage.store().get(key), source.get("mime"))
        upload_id = f"upload-{source['id']}"
        uploads.append(
            {
                "id": upload_id,
                "uri": f"gemzy-business://{source['id']}",
                "base64": base64.b64encode(data).decode("ascii"),
                "mimeType": mime,
                "fileSize": len(data),
                "width": source.get("width"),
                "height": source.get("height"),
                "name": f"{source['id']}",
            }
        )
        items.append({"id": f"{slot['product_id']}-{index}", "type": config.get("category") or "jewelry", "size": "", "uploadId": upload_id})
    if not uploads:
        raise RuntimeError("slot has no source images")
    model_cfg = config.get("model")
    if config.get("task") == "on-model":
        if not model_cfg:
            raise RuntimeError("on-model slot without model")
        model = {
            "id": model_cfg["id"],
            "slug": model_cfg.get("slug") or "model",
            "name": model_cfg.get("name") or "Model",
            "planTier": model_cfg.get("plan") or "Free",
            "gender": model_cfg.get("gender"),
            "imageUri": model_cfg.get("imageUrl"),
        }
    else:
        model = dict(PURE_JEWELRY_MODEL)
    style = {
        "task_type": "on-model" if config.get("task") == "on-model" else "pure-jewelry",
        "product": config.get("category") or "jewelry",
        "onboarding_guest": "false",
        "creative_direction": creative_direction(config, slot.get("regenerate_notes")),
    }
    exclusions = creative_exclusions(config)
    if exclusions:
        style["creative_exclusions"] = exclusions
    aspect = config.get("aspect") or "1:1"
    quality = config.get("quality") or "2K"
    return CreateGenerationPayload(
        uploads=uploads,
        items=items,
        model=model,
        style=style,
        mode="ADVANCED",
        aspect=aspect,
        dims=dims_for(aspect, quality),
        looks=1,
        quality=quality,
        plan="Designer",
        creditsNeeded=0,
    )


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------


async def dispatch_slot(slot: dict[str, Any], run: dict[str, Any]) -> bool:
    """Send one claimed slot (state 'dispatching') to the worker."""

    from .. import generations
    from ..generation_state import create_job, mark_failed, save_job
    from ..schemas import UserState

    job_id = uuid4().hex
    try:
        payload = await asyncio.to_thread(build_generation_payload, slot, run)
        for upload in payload.uploads:
            generations._process_upload(upload)
        user = UserState(id=str(run.get("requested_by") or ""), plan="Designer", credits=0)
        callback_url = generations._build_callback_url(job_id)
        target_url = generations._resolve_generation_url(None)
        forwarded = generations._build_generation_payload(payload, user, job_id, callback_url)
        forwarded["job"]["priority"] = "batch"
    except Exception:
        logger.exception("Failed to build generation request for slot %s", slot["id"])
        await asyncio.to_thread(_attempt_failed, slot, "build_failed")
        return False

    job = create_job(
        job_id,
        user.id,
        1,
        model_id=payload.model.id,
        model_name=payload.model.name,
        style=payload.style,
        aspect=payload.aspect,
        dims={"w": payload.dims.w, "h": payload.dims.h},
        quality=payload.quality,
        job_type=BATCH_JOB_TYPE,
        analytics_context={"batch_slot_id": str(slot["id"]), "org_id": str(slot["org_id"]), "run_id": str(run["id"])},
    )
    await asyncio.to_thread(generations._store_dispatch_request, job, target_url, forwarded)
    claimed = await asyncio.to_thread(
        _cas_slot, str(slot["id"]), {"state": "dispatching"}, {"state": "generating", "current_job_id": job_id}
    )
    if not claimed:
        mark_failed(job, "Slot no longer dispatchable")
        return False
    try:
        await generations._forward_generation_request(target_url, forwarded)
    except Exception:
        logger.warning("Dispatch failed for slot %s", slot["id"], exc_info=True)
        mark_failed(job, "Dispatch failed")  # listener records the failed attempt
        return False
    save_job(job)
    return True


def _claim_for_dispatch(slot: dict[str, Any]) -> bool:
    return _cas_slot(
        str(slot["id"]),
        {"state": "pending", "attempts": int(slot.get("attempts") or 0)},
        {"state": "dispatching", "attempts": int(slot.get("attempts") or 0) + 1, "error_code": None},
    )


def _inflight_count(org_id: str | None = None) -> int:
    query = db().table("batch_slots").select("id").in_("state", ["dispatching", "generating"])
    if org_id:
        query = query.eq("org_id", org_id)
    return len(query.execute().data or [])


def select_dispatchable() -> list[tuple[dict, dict]]:
    """Pick (slot, run) pairs within org and global concurrency caps."""

    runs = (
        db().table("batch_runs").select("*").in_("state", ["queued", "running"]).order("created_at").execute().data or []
    )
    if not runs:
        return []
    budget = global_max_inflight() - _inflight_count()
    if budget <= 0:
        return []
    orgs = {
        str(o["id"]): o
        for o in (db().table("organizations").select("*").in_("id", list({str(r["org_id"]) for r in runs})).execute().data or [])
    }
    picks: list[tuple[dict, dict]] = []
    # Round-robin across orgs so one big run can't starve another org.
    capacity: dict[str, int] = {}
    for org_id, org in orgs.items():
        if org.get("status") != "active" or not org.get("business_enabled"):
            capacity[org_id] = 0
            continue
        capacity[org_id] = max(0, int(org.get("max_concurrent_jobs") or 4) - _inflight_count(org_id))
    pending_by_run: dict[str, list[dict]] = {}
    for run in runs:
        if capacity.get(str(run["org_id"]), 0) <= 0:
            continue
        rows = (
            db().table("batch_slots").select("*").eq("run_id", run["id"]).eq("state", "pending").order("position").limit(20).execute().data
            or []
        )
        if rows:
            pending_by_run[str(run["id"])] = rows
    run_by_id = {str(r["id"]): r for r in runs}
    progress = True
    while budget > 0 and progress:
        progress = False
        served_orgs: set[str] = set()
        for run_id, rows in list(pending_by_run.items()):
            run = run_by_id[run_id]
            org_id = str(run["org_id"])
            if org_id in served_orgs or capacity.get(org_id, 0) <= 0 or not rows or budget <= 0:
                continue
            picks.append((rows.pop(0), run))
            capacity[org_id] -= 1
            budget -= 1
            served_orgs.add(org_id)
            progress = True
    return picks


async def dispatch_tick() -> int:
    picks = await asyncio.to_thread(select_dispatchable)
    dispatched = 0
    for slot, run in picks:
        if not await asyncio.to_thread(_claim_for_dispatch, slot):
            continue
        if run["state"] == "queued":
            await asyncio.to_thread(
                lambda: db().table("batch_runs").update({"state": "running", "updated_at": now_iso()}).eq("id", run["id"]).eq("state", "queued").execute()
            )
        slot = {**slot, "state": "dispatching", "attempts": int(slot.get("attempts") or 0) + 1}
        if await dispatch_slot(slot, run):
            dispatched += 1
    return dispatched


# ---------------------------------------------------------------------------
# Results and failures (called from the generation pipeline)
# ---------------------------------------------------------------------------


def _slot_for_job(job) -> dict | None:
    slot_id = (job.analytics_context or {}).get("batch_slot_id")
    if not slot_id:
        return None
    slot = load_slot(str(slot_id))
    if slot is None or slot.get("current_job_id") != job.id:
        return None  # superseded attempt
    return slot


def persist_batch_result(job, image_bytes: bytes):
    """Store a delivered image as an org asset and advance the slot."""

    from ..schemas import GenerationResultPayload

    slot = _slot_for_job(job)
    if slot is None or slot.get("state") != "generating":
        logger.info("Ignoring batch result for job %s (slot superseded or finished)", job.id)
        return GenerationResultPayload(metadata={"ignored": True})
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            width, height = img.size
            img.verify()
    except Exception:
        logger.warning("Batch job %s returned an unreadable image", job.id)
        _attempt_failed(slot, "invalid_output")
        return GenerationResultPayload(metadata={"ignored": True})
    asset_id = str(uuid4())
    key = storage.org_key(str(slot["org_id"]), "generated", str(slot["run_id"]), str(slot["id"]), f"{asset_id}.png")
    storage.store().put(key, image_bytes, "image/png")
    db().table("generated_assets").insert(
        {
            "id": asset_id,
            "org_id": slot["org_id"],
            "run_id": slot["run_id"],
            "slot_id": slot["id"],
            "job_id": job.id,
            "attempt_no": int(slot.get("attempts") or 1),
            "storage_key": key,
            "sha256": hashlib.sha256(image_bytes).hexdigest(),
            "width": width,
            "height": height,
            "created_at": now_iso(),
        }
    ).execute()
    run = load_run_row(str(slot["run_id"])) or {}
    next_state = "qc_pending" if run.get("qc_enabled") else "ready"
    if _cas_slot(
        str(slot["id"]),
        {"state": "generating", "current_job_id": job.id},
        {"state": next_state, "current_asset_id": asset_id, "review_state": "pending", "error_code": None},
    ):
        settle_generation(slot)
        refresh_run_state(str(slot["run_id"]))
    return GenerationResultPayload(storagePath=key, metadata={"assetId": asset_id})


def settle_generation(slot: dict[str, Any]) -> None:
    """Charge a slot once per delivery cycle (technical retries are free)."""

    if not _cas_slot(str(slot["id"]), {"charged": False}, {"charged": True}):
        return
    cost = int((slot.get("resolved_config") or {}).get("creditCost") or 0)
    cycle = int((slot.get("resolved_config") or {}).get("chargeCycle") or 0)
    ledger_apply(
        str(slot["org_id"]),
        op_key=f"slot:{slot['id']}:gen:{cycle}",
        kind="settle",
        amount=0,
        units=cost,
        category="generation",
        run_id=str(slot["run_id"]),
    )


def _attempt_failed(slot: dict[str, Any], code: str) -> None:
    attempts = int(slot.get("attempts") or 0)
    run = load_run_row(str(slot["run_id"])) or {}
    retry = attempts < max_slot_attempts() and run.get("state") not in ("cancelling", "cancelled")
    changes = {"state": "pending" if retry else "failed", "error_code": code, "current_job_id": None}
    if _cas_slot(str(slot["id"]), {"state": ["dispatching", "generating"]}, changes):
        refresh_run_state(str(slot["run_id"]))


def on_job_terminal(job) -> None:
    """generation_state listener: a batch job finished or failed."""

    if getattr(job, "job_type", None) != BATCH_JOB_TYPE:
        return
    slot = _slot_for_job(job)
    if slot is None or slot.get("state") not in ("dispatching", "generating"):
        return
    # Completed with a stored result already moved the slot on; anything left
    # in 'generating' here means no usable image arrived.
    code = "generation_failed" if job.status == "failed" else "no_output"
    _attempt_failed(slot, code)


# ---------------------------------------------------------------------------
# Run state and settlement
# ---------------------------------------------------------------------------


def refresh_run_state(run_id: str) -> str | None:
    run = load_run_row(run_id)
    if run is None:
        return None
    states = [r["state"] for r in (db().table("batch_slots").select("state").eq("run_id", run_id).execute().data or [])]
    in_flight = sum(1 for s in states if s in ("dispatching", "generating"))
    active = sum(1 for s in states if s in ("pending", "dispatching", "generating", "qc_pending"))
    ready = sum(1 for s in states if s == "ready")
    current = run["state"]
    target = current
    if current == "cancelling":
        if in_flight == 0 and not any(s == "qc_pending" for s in states):
            target = "cancelled"
    elif current == "paused":
        target = "paused"
    elif active:
        # A finished run becomes active again when a slot is regenerated.
        started = any(s != "pending" for s in states)
        target = "queued" if current == "queued" and not started else "running"
    else:
        failed_or_cancelled = len(states) - ready
        target = "completed" if failed_or_cancelled == 0 else ("failed" if ready == 0 else "completed_with_errors")
    if target != current:
        changes: dict[str, Any] = {"state": target, "updated_at": now_iso()}
        if target in ("completed", "completed_with_errors", "failed", "cancelled"):
            changes["completed_at"] = now_iso()
        resp = (
            db().table("batch_runs").update(changes, count="exact").eq("id", run_id).eq("state", current).execute()
        )
        if not resp.count:
            return refresh_run_state(run_id)
    if target in ("completed", "completed_with_errors", "failed", "cancelled"):
        release_unused(run)
    return target


def release_unused(run: dict[str, Any]) -> int:
    """Return whatever the run reserved but didn't consume. The op key encodes
    the ledger position, so concurrent finalizers release once."""

    rows = db().table("org_credit_ledger").select("kind,amount,units").eq("run_id", run["id"]).execute().data or []
    reserved = sum(-int(r["amount"]) for r in rows if r["kind"] == "reserve")
    consumed = sum(int(r.get("units") or 0) for r in rows if r["kind"] == "settle")
    released = sum(int(r["amount"]) for r in rows if r["kind"] == "release")
    remaining = reserved - consumed - released
    if remaining <= 0:
        return 0
    ledger_apply(
        str(run["org_id"]),
        op_key=f"run:{run['id']}:release:{reserved}:{consumed}:{released}",
        kind="release",
        amount=remaining,
        category="batch",
        run_id=str(run["id"]),
        note="Unused reservation returned",
    )
    return remaining


# ---------------------------------------------------------------------------
# Housekeeping
# ---------------------------------------------------------------------------


def recover_stuck_slots() -> int:
    """Slots stuck mid-dispatch (crash between claim and send) or generating
    long after their job went away get another attempt."""

    from ..generation_state import get_job

    now = datetime.now(timezone.utc)
    fixed = 0
    rows = db().table("batch_slots").select("*").in_("state", ["dispatching", "generating"]).execute().data or []
    for slot in rows:
        age = (now - _parse(slot.get("updated_at"))).total_seconds()
        if slot["state"] == "dispatching" and age > DISPATCH_STALE_SECONDS:
            _attempt_failed(slot, "dispatch_interrupted")
            fixed += 1
        elif slot["state"] == "generating":
            job = get_job(slot["current_job_id"]) if slot.get("current_job_id") else None
            if job is None and age > GENERATING_STALE_SECONDS:
                _attempt_failed(slot, "job_lost")
                fixed += 1
            elif job is not None and job.status == "failed":
                _attempt_failed(slot, "generation_failed")
                fixed += 1
    return fixed


async def engine_tick() -> None:
    """One pass: recover, dispatch, quality checks."""

    await asyncio.to_thread(recover_stuck_slots)
    await dispatch_tick()
    from .qc import qc_tick

    await qc_tick()


def register() -> None:
    """Hook the engine into the generation pipeline (idempotent)."""

    from ..generation_state import register_terminal_listener

    register_terminal_listener(on_job_terminal)
