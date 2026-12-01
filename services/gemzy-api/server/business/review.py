"""Human review: approve/reject exact assets, bulk approve, regenerate with
notes (a new, quoted charge), and per-slot history."""

from __future__ import annotations

import logging
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from . import storage
from .batch import SlotView, qc_cost_per_check, slot_views
from .core import (
    OrgContext,
    audit,
    authorize,
    charge_org,
    conflict,
    db,
    first,
    get_org_context,
    is_uuid,
    new_id,
    not_found,
    now_iso,
    require_business_api,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/business/v1", tags=["business"], dependencies=[Depends(require_business_api)])

MAX_NOTES = 1000


class ReviewPayload(BaseModel):
    decision: Literal["approve", "reject"]
    assetId: str
    notes: str | None = Field(default=None, max_length=MAX_NOTES)


class BulkReviewPayload(BaseModel):
    slotIds: list[str] = Field(min_length=1, max_length=1000)
    decision: Literal["approve", "reject"]


class BulkReviewResponse(BaseModel):
    updated: int
    skipped: int


class RegeneratePayload(BaseModel):
    notes: str = Field(min_length=3, max_length=MAX_NOTES)


class RegenerateQuote(BaseModel):
    credits: int
    generationCredits: int
    qcCredits: int


class HistoryEntry(BaseModel):
    assetId: str
    url: str | None = None
    attemptNo: int
    createdAt: str
    qcStatus: str | None = None
    qcSummary: str | None = None
    findings: list[dict[str, Any]] = Field(default_factory=list)
    current: bool = False


class ReviewEntry(BaseModel):
    decision: str
    notes: str | None = None
    reviewerId: str | None = None
    assetId: str | None = None
    createdAt: str


class SlotDetail(BaseModel):
    slot: SlotView
    history: list[HistoryEntry]
    reviews: list[ReviewEntry]


def _load_slot(ctx: OrgContext, slot_id: str) -> dict:
    if not is_uuid(slot_id):
        raise not_found("Image not found")
    row = first(db().table("batch_slots").select("*").eq("id", slot_id).eq("org_id", ctx.org_id).limit(1).execute().data)
    if row is None:
        raise not_found("Image not found")
    return row


def _record_review(ctx: OrgContext, slot: dict, decision: str, asset_id: str | None, notes: str | None) -> None:
    db().table("reviews").insert(
        {
            "id": new_id(),
            "org_id": ctx.org_id,
            "slot_id": slot["id"],
            "asset_id": asset_id,
            "reviewer_id": ctx.user.id,
            "decision": decision,
            "notes": (notes or "").strip() or None,
            "created_at": now_iso(),
        }
    ).execute()


def _apply_review(ctx: OrgContext, slot: dict, decision: str, asset_id: str, notes: str | None) -> bool:
    """Approve/reject only the exact current asset of a ready slot."""

    if slot.get("state") != "ready" or str(slot.get("current_asset_id")) != asset_id:
        return False
    target = "approved" if decision == "approve" else "rejected"
    resp = (
        db()
        .table("batch_slots")
        .update({"review_state": target, "updated_at": now_iso()}, count="exact")
        .eq("id", slot["id"])
        .eq("org_id", ctx.org_id)
        .eq("state", "ready")
        .eq("current_asset_id", asset_id)
        .execute()
    )
    if not resp.count:
        return False
    _record_review(ctx, slot, decision, asset_id, notes)
    return True


@router.get("/orgs/{org_id}/slots/{slot_id}", response_model=SlotDetail)
def get_slot(slot_id: str, ctx: OrgContext = Depends(get_org_context)) -> SlotDetail:
    authorize(ctx, "batches.read")
    slot = _load_slot(ctx, slot_id)
    view = slot_views([slot], with_sources=True)[0]
    assets = db().table("generated_assets").select("*").eq("slot_id", slot["id"]).order("created_at", desc=True).execute().data or []
    ids = [str(a["id"]) for a in assets]
    qc = {str(q["asset_id"]): q for q in (db().table("qc_evaluations").select("*").in_("asset_id", ids).execute().data or [] if ids else [])}
    history = [
        HistoryEntry(
            assetId=str(a["id"]),
            url=storage.read_url(a["storage_key"]),
            attemptNo=int(a.get("attempt_no") or 1),
            createdAt=str(a.get("created_at")),
            qcStatus=(qc.get(str(a["id"])) or {}).get("decision"),
            qcSummary=(qc.get(str(a["id"])) or {}).get("summary"),
            findings=(qc.get(str(a["id"])) or {}).get("findings_json") or [],
            current=str(a["id"]) == str(slot.get("current_asset_id")),
        )
        for a in assets
    ]
    reviews = db().table("reviews").select("*").eq("slot_id", slot["id"]).order("created_at", desc=True).execute().data or []
    return SlotDetail(
        slot=view,
        history=history,
        reviews=[
            ReviewEntry(
                decision=r["decision"],
                notes=r.get("notes"),
                reviewerId=str(r["reviewer_id"]) if r.get("reviewer_id") else None,
                assetId=str(r["asset_id"]) if r.get("asset_id") else None,
                createdAt=str(r.get("created_at")),
            )
            for r in reviews
        ],
    )


@router.post("/orgs/{org_id}/slots/{slot_id}/review", response_model=SlotDetail)
def review_slot(slot_id: str, payload: ReviewPayload, request: Request, ctx: OrgContext = Depends(get_org_context)) -> SlotDetail:
    authorize(ctx, "reviews.approve")
    slot = _load_slot(ctx, slot_id)
    if not _apply_review(ctx, slot, payload.decision, payload.assetId, payload.notes):
        raise conflict("This image changed or isn't ready for review. Refresh and try again.", "stale_asset")
    audit(
        ctx,
        f"review.{payload.decision}d",
        "batch_slot",
        str(slot["id"]),
        change={"assetId": payload.assetId, "runId": str(slot["run_id"])},
        request=request,
    )
    return get_slot(slot_id, ctx)


@router.post("/orgs/{org_id}/reviews/bulk", response_model=BulkReviewResponse)
def bulk_review(payload: BulkReviewPayload, request: Request, ctx: OrgContext = Depends(get_org_context)) -> BulkReviewResponse:
    authorize(ctx, "reviews.approve")
    ids = [i for i in payload.slotIds if is_uuid(i)]
    rows = db().table("batch_slots").select("*").eq("org_id", ctx.org_id).in_("id", ids).execute().data or []
    updated = 0
    for slot in rows:
        # Only ready slots with an image are eligible; everything else is skipped.
        if slot.get("current_asset_id") and _apply_review(ctx, slot, payload.decision, str(slot["current_asset_id"]), None):
            updated += 1
    skipped = len(payload.slotIds) - updated
    if updated:
        audit(ctx, f"review.bulk_{payload.decision}d", "batch_slot", None, change={"count": updated}, request=request)
    return BulkReviewResponse(updated=updated, skipped=skipped)


def _regenerate_cost(slot: dict, run: dict) -> RegenerateQuote:
    generation = int((slot.get("resolved_config") or {}).get("creditCost") or 0)
    qc = qc_cost_per_check() if run.get("qc_enabled") else 0
    return RegenerateQuote(credits=generation + qc, generationCredits=generation, qcCredits=qc)


@router.get("/orgs/{org_id}/slots/{slot_id}/regenerate/quote", response_model=RegenerateQuote)
def regenerate_quote(slot_id: str, ctx: OrgContext = Depends(get_org_context)) -> RegenerateQuote:
    authorize(ctx, "batches.regenerate")
    slot = _load_slot(ctx, slot_id)
    run = first(db().table("batch_runs").select("*").eq("id", slot["run_id"]).limit(1).execute().data) or {}
    return _regenerate_cost(slot, run)


@router.post("/orgs/{org_id}/slots/{slot_id}/regenerate", response_model=SlotDetail)
def regenerate_slot(
    slot_id: str, payload: RegeneratePayload, request: Request, ctx: OrgContext = Depends(get_org_context)
) -> SlotDetail:
    """'Not satisfied': a new attempt with the reviewer's notes. The previous
    image stays in the slot history. This is a new charge."""

    authorize(ctx, "batches.regenerate")
    slot = _load_slot(ctx, slot_id)
    run = first(db().table("batch_runs").select("*").eq("id", slot["run_id"]).eq("org_id", ctx.org_id).limit(1).execute().data)
    if run is None:
        raise not_found("Run not found")
    if run["state"] in ("cancelling", "cancelled", "paused"):
        raise conflict("Resume the run before regenerating images.", "run_not_active")
    if slot["state"] not in ("ready", "failed"):
        raise conflict("This image is still being generated.", "slot_busy")
    config = dict(slot.get("resolved_config") or {})
    cycle = int(config.get("chargeCycle") or 0) + 1
    cost = _regenerate_cost(slot, run)
    charge_org(
        ctx,
        op_key=f"slot:{slot['id']}:regen:{cycle}",
        amount=cost.credits,
        category="regenerate",
        run_id=str(run["id"]),
        note="Regenerate with notes",
    )
    config["chargeCycle"] = cycle
    resp = (
        db()
        .table("batch_slots")
        .update(
            {
                "state": "pending",
                "review_state": "pending",
                "attempts": 0,
                "charged": False,
                "current_job_id": None,
                "error_code": None,
                "regenerate_notes": payload.notes.strip(),
                "resolved_config": config,
                "updated_at": now_iso(),
            },
            count="exact",
        )
        .eq("id", slot["id"])
        .eq("state", slot["state"])
        .execute()
    )
    if not resp.count:
        # Someone else changed it first: give the charge back.
        from .core import ledger_apply

        ledger_apply(
            ctx.org_id,
            op_key=f"slot:{slot['id']}:regen:{cycle}:rollback",
            kind="release",
            amount=cost.credits,
            run_id=str(run["id"]),
        )
        raise conflict("This image changed. Refresh and try again.", "slot_busy")
    _record_review(ctx, slot, "regenerate", str(slot["current_asset_id"]) if slot.get("current_asset_id") else None, payload.notes)
    from .engine import refresh_run_state

    refresh_run_state(str(run["id"]))
    audit(
        ctx,
        "batch.slot_regenerated",
        "batch_slot",
        str(slot["id"]),
        change={"credits": cost.credits, "runId": str(run["id"])},
        request=request,
    )
    return get_slot(slot_id, ctx)
