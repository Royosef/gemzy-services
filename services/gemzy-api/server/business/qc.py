"""Advisory quality checks for batch outputs (Phase 3).

For each slot in 'qc_pending' the generated image and its product references
are sent to generation-server's /qc/evaluate. Findings are stored and shown to
reviewers as warnings; the slot always moves on to 'ready'. A missing or failed
evaluator never blocks anything and is never charged.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import time
from typing import Any

import httpx

from . import storage
from .core import db, first, ledger_apply, new_id, now_iso

logger = logging.getLogger(__name__)

_IN_PROGRESS: set[str] = set()
QC_BATCH_SIZE = 4


def _qc_url() -> str | None:
    explicit = os.getenv("GENERATION_QC_URL", "").strip()
    if explicit:
        return explicit
    base = os.getenv("GENERATION_SERVER_URL", "").strip()
    if not base:
        return None
    return f"{base.rstrip('/')}/qc/evaluate"


async def _call_evaluator(payload: dict[str, Any]) -> dict[str, Any] | None:
    url = _qc_url()
    if not url:
        return None
    headers: dict[str, str] = {}
    secret = os.getenv("GENERATION_SHARED_SECRET", "").strip()
    if secret:
        headers["X-Generation-Secret"] = secret
    timeout = float(os.getenv("BUSINESS_QC_TIMEOUT", "90"))
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.post(url, json=payload, headers=headers)
    if response.status_code >= 400:
        logger.warning("QC evaluator returned %s", response.status_code)
        return None
    data = response.json()
    return data if isinstance(data, dict) else None


def decision_for(findings: list[dict[str, Any]], available: bool) -> str:
    if not available:
        return "unavailable"
    return "warnings" if any(f.get("status") in ("issue", "uncertain") for f in findings) else "pass"


def _build_request(slot: dict[str, Any], asset: dict[str, Any]) -> dict[str, Any]:
    config = slot.get("resolved_config") or {}
    org_id = str(slot["org_id"])
    refs = []
    for source in (config.get("sources") or [])[:4]:
        if storage.key_belongs_to_org(source["key"], org_id):
            refs.append(
                {
                    "base64": base64.b64encode(storage.store().get(source["key"])).decode("ascii"),
                    "mimeType": source.get("mime") or "image/png",
                }
            )
    output = storage.store().get(asset["storage_key"])
    return {
        "references": refs,
        "output": {"base64": base64.b64encode(output).decode("ascii"), "mimeType": "image/png"},
        "category": config.get("category") or "jewelry",
        "shotType": config.get("templateName") or slot.get("slot_key") or "",
    }


def _record(slot: dict[str, Any], asset: dict[str, Any], result: dict[str, Any] | None, latency_ms: int) -> None:
    from .engine import _cas_slot, refresh_run_state

    available = bool(result and result.get("available"))
    findings = [f for f in ((result or {}).get("findings") or []) if isinstance(f, dict)] if available else []
    decision = decision_for(findings, available)
    existing = first(db().table("qc_evaluations").select("id").eq("asset_id", asset["id"]).limit(1).execute().data)
    if existing is None:
        try:
            db().table("qc_evaluations").insert(
                {
                    "id": new_id(),
                    "org_id": slot["org_id"],
                    "slot_id": slot["id"],
                    "asset_id": asset["id"],
                    "evaluator_version": str((result or {}).get("evaluatorVersion") or "none"),
                    "decision": decision,
                    "findings_json": findings,
                    "summary": str((result or {}).get("summary") or "")[:500],
                    "latency_ms": latency_ms,
                    "created_at": now_iso(),
                }
            ).execute()
        except Exception:
            logger.warning("QC evaluation for asset %s already recorded", asset["id"])
    if available:
        units = int(os.getenv("BUSINESS_QC_CREDITS_PER_CHECK", "1") or 0)
        if units > 0:
            ledger_apply(
                str(slot["org_id"]),
                op_key=f"slot:{slot['id']}:qc:{asset['id']}",
                kind="settle",
                amount=0,
                units=units,
                category="qc",
                run_id=str(slot["run_id"]),
            )
    if _cas_slot(str(slot["id"]), {"state": "qc_pending", "current_asset_id": asset["id"]}, {"state": "ready"}):
        refresh_run_state(str(slot["run_id"]))


async def evaluate_slot(slot: dict[str, Any]) -> None:
    asset = first(
        db().table("generated_assets").select("*").eq("id", slot.get("current_asset_id")).limit(1).execute().data
    ) if slot.get("current_asset_id") else None
    if asset is None:
        from .engine import _cas_slot

        _cas_slot(str(slot["id"]), {"state": "qc_pending"}, {"state": "ready"})
        return
    started = time.monotonic()
    result: dict[str, Any] | None = None
    try:
        request = await asyncio.to_thread(_build_request, slot, asset)
        if request["references"]:
            result = await _call_evaluator(request)
    except Exception:
        logger.warning("QC failed for slot %s", slot["id"], exc_info=True)
        result = None
    await asyncio.to_thread(_record, slot, asset, result, int((time.monotonic() - started) * 1000))


async def qc_tick() -> int:
    rows = await asyncio.to_thread(
        lambda: db().table("batch_slots").select("*").eq("state", "qc_pending").order("updated_at").limit(QC_BATCH_SIZE * 2).execute().data
        or []
    )
    todo = [r for r in rows if str(r["id"]) not in _IN_PROGRESS][:QC_BATCH_SIZE]
    for row in todo:
        _IN_PROGRESS.add(str(row["id"]))

    async def run(row: dict[str, Any]) -> None:
        try:
            await evaluate_slot(row)
        finally:
            _IN_PROGRESS.discard(str(row["id"]))

    await asyncio.gather(*(run(r) for r in todo))
    return len(todo)
