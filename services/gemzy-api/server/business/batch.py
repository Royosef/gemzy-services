"""Batch runs: shot plan resolution, quotes, launch, run view, controls, export.

A slot is one intended deliverable: item (product or variant) x shot template x
output index. Inputs are frozen into ``resolved_config`` at launch; later
catalog/preset edits never change a launched run.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import zipfile
from typing import Any, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request, status
from pydantic import BaseModel, Field

from . import storage
from .catalog import assets_by_id, load_workset, normalize_category, workset_item_rows
from .core import (
    OrgContext,
    audit,
    authorize,
    bad_request,
    charge_org,
    conflict,
    db,
    first,
    get_org_context,
    is_uuid,
    ledger_apply,
    load_brand,
    new_id,
    not_found,
    now_iso,
    org_balance,
    require_business_api,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/business/v1", tags=["business"], dependencies=[Depends(require_business_api)])

COST_PER_OUTPUT = {"1080p": 4, "2K": 5, "4K": 7}  # mirrors generations.COST_PER_LOOK
ASPECTS = ("1:1", "2:3", "3:2", "3:4", "4:3", "4:5", "9:16", "16:9")
MAX_SOURCES_PER_SLOT = 4
ACTIVE_SLOT_STATES = ("pending", "dispatching", "generating", "qc_pending")
IN_FLIGHT_STATES = ("dispatching", "generating")
TERMINAL_RUN_STATES = ("cancelled", "completed", "completed_with_errors", "failed")


def qc_cost_per_check() -> int:
    try:
        return max(0, int(os.getenv("BUSINESS_QC_CREDITS_PER_CHECK", "1")))
    except ValueError:
        return 1


# ---------------------------------------------------------------------------
# Shot templates (public, versioned with code)
# ---------------------------------------------------------------------------

_WORN = {
    "ring": "Close-up of the ring worn on a relaxed hand; the ring is sharp and clearly visible.",
    "earrings": "Ear and jawline crop showing the earrings worn. Show the pair exactly as in the references.",
    "necklace": "Neck and decolletage crop showing the necklace worn and its full drop.",
    "pendant": "Neck and decolletage crop showing the pendant worn on its chain.",
    "bracelet": "Wrist crop showing the bracelet worn.",
    "anklet": "Ankle crop showing the anklet worn.",
    "brooch": "Chest or lapel crop showing the brooch pinned to clothing.",
    "set": "Crop that shows every piece of the set worn together.",
}

SHOT_TEMPLATES: dict[str, dict[str, Any]] = {
    "packshot": {
        "name": "Packshot",
        "description": "Clean e-commerce shot on a seamless background.",
        "task": "pure-jewelry",
        "aspect": "1:1",
        "direction": (
            "Clean e-commerce packshot on a seamless light background. The full piece is visible and "
            "centered, evenly lit, with true-to-life metal and stone colors."
        ),
    },
    "hero": {
        "name": "Hero",
        "description": "Premium product hero with styled surface and light.",
        "task": "pure-jewelry",
        "aspect": "4:5",
        "direction": (
            "Premium hero product image on a refined surface with soft directional light. The jewelry is "
            "the clear focal point."
        ),
    },
    "detail": {
        "name": "Detail",
        "description": "Macro shot of settings, stones and finish.",
        "task": "pure-jewelry",
        "aspect": "4:5",
        "direction": (
            "Macro detail image that shows craftsmanship: settings, prongs, stones and finish in sharp focus. "
            "Do not invent details that aren't visible in the references."
        ),
    },
    "on_model": {
        "name": "On-model close-up",
        "description": "Worn on a model, cropped by jewelry type.",
        "task": "on-model",
        "aspect": "4:5",
        "direction": "On-model close-up that shows the piece worn.",
        "category": _WORN,
    },
    "lifestyle": {
        "name": "Lifestyle",
        "description": "Natural moment with the piece worn.",
        "task": "on-model",
        "aspect": "4:5",
        "direction": "Natural lifestyle moment with the jewelry worn and clearly visible.",
        "category": _WORN,
    },
    "campaign": {
        "name": "Campaign",
        "description": "Editorial campaign image.",
        "task": "on-model",
        "aspect": "4:5",
        "direction": "Editorial campaign image with considered styling; the jewelry stays the hero.",
        "category": _WORN,
    },
}

_CATEGORY_RULES = {
    "earrings": "If the references show a pair, keep it a pair; never show a single earring instead of a pair.",
    "set": "Show every piece in the set exactly as in the references. Never merge pieces or drop one.",
}


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

Quality = Literal["1080p", "2K", "4K"]
Aspect = Literal["1:1", "2:3", "3:2", "3:4", "4:3", "4:5", "9:16", "16:9"]


class SlotSpec(BaseModel):
    templateKey: str
    outputs: int = Field(default=1, ge=1, le=4)
    aspect: Aspect | None = None
    quality: Quality | None = None


class CategoryOverride(BaseModel):
    aspect: Aspect | None = None
    direction: str | None = Field(default=None, max_length=600)
    skipTemplates: list[str] = Field(default_factory=list)


class ItemOverride(BaseModel):
    productId: str
    variantId: str | None = None
    direction: str | None = Field(default=None, max_length=600)
    exclude: bool = False


class RunConfig(BaseModel):
    worksetId: str
    slots: list[SlotSpec] = Field(min_length=1, max_length=6)
    defaultQuality: Quality = "2K"
    defaultAspect: Aspect | None = None
    categoryOverrides: dict[str, CategoryOverride] = Field(default_factory=dict)
    itemOverrides: list[ItemOverride] = Field(default_factory=list, max_length=5000)
    modelId: str | None = None
    presetVersionId: str | None = None
    qcEnabled: bool = True
    negativeConstraints: str | None = Field(default=None, max_length=600)


class LaunchPayload(RunConfig):
    name: str = Field(min_length=1, max_length=200)
    idempotencyKey: str = Field(min_length=8, max_length=120)


class ShotTemplate(BaseModel):
    key: str
    name: str
    description: str
    task: str
    aspect: str
    needsModel: bool


class ShotTemplateList(BaseModel):
    templates: list[ShotTemplate]
    qualities: dict[str, int]
    qcCreditsPerCheck: int


class InvalidItem(BaseModel):
    productId: str
    variantId: str | None = None
    title: str
    reason: str


class QuotePreviewItem(BaseModel):
    productId: str
    variantId: str | None = None
    title: str
    category: str
    sku: str | None = None
    sourceCount: int
    usesProductImages: bool
    slots: int


class Quote(BaseModel):
    items: int
    validItems: int
    slots: int
    generationCredits: int
    qcCredits: int
    totalCredits: int
    balance: int
    maxSlotsPerRun: int
    invalidItems: list[InvalidItem]
    warnings: list[str]
    preview: list[QuotePreviewItem]


class RunCounts(BaseModel):
    total: int = 0
    pending: int = 0
    generating: int = 0
    qcPending: int = 0
    ready: int = 0
    failed: int = 0
    cancelled: int = 0
    approved: int = 0
    rejected: int = 0


class Run(BaseModel):
    id: str
    brandId: str
    worksetId: str | None = None
    name: str
    state: str
    qcEnabled: bool
    reservedCredits: int
    consumedCredits: int
    counts: RunCounts
    progress: float
    requestedBy: str | None = None
    createdAt: str | None = None
    completedAt: str | None = None
    config: dict[str, Any] = Field(default_factory=dict)
    # A few recent output thumbnails (list view only).
    coverUrls: list[str] = Field(default_factory=list)


class RunListResponse(BaseModel):
    runs: list[Run]


class QcFinding(BaseModel):
    check: str
    status: str
    severity: str | None = None
    note: str | None = None


class SlotView(BaseModel):
    id: str
    productId: str
    variantId: str | None = None
    title: str
    category: str
    sku: str | None = None
    templateKey: str
    templateName: str
    outputIndex: int
    state: str
    reviewState: str
    attempts: int
    errorCode: str | None = None
    assetId: str | None = None
    assetUrl: str | None = None
    sourceUrls: list[str] = Field(default_factory=list)
    qcStatus: str | None = None
    qcFindings: list[QcFinding] = Field(default_factory=list)
    regenerateNotes: str | None = None
    history: list[dict[str, Any]] = Field(default_factory=list)


class SlotListResponse(BaseModel):
    slots: list[SlotView]
    total: int
    nextOffset: int | None = None


class ExportPayload(BaseModel):
    runId: str
    slotIds: list[str] | None = Field(default=None, max_length=5000)


class ExportView(BaseModel):
    id: str
    runId: str
    state: str
    itemCount: int
    downloadUrl: str | None = None
    error: str | None = None
    createdAt: str | None = None


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------


def _item_key(product_id: str, variant_id: str | None) -> str:
    return f"{product_id}:{variant_id or ''}"


def compose_direction(template: dict, category: str, *, category_direction: str | None, item_direction: str | None) -> str:
    """Slot requirements, most specific first. Product fidelity rules come from
    the prompt engine and always outrank this text."""

    lines = [template["direction"]]
    worn = (template.get("category") or {}).get(category)
    if worn:
        lines.append(worn)
    if category in _CATEGORY_RULES:
        lines.append(_CATEGORY_RULES[category])
    if category_direction:
        lines.append(category_direction.strip())
    if item_direction:
        lines.append(item_direction.strip())
    return "\n".join(lines)


def resolve_plan(ctx: OrgContext, config: RunConfig, *, preset_override: dict[str, Any] | None = None) -> dict[str, Any]:
    """Expand a workset and shot plan into slot specs (no writes).

    ``preset_override`` is a ready preset snapshot (used by draft previews)."""

    workset = load_workset(ctx, config.worksetId)
    unknown = [s.templateKey for s in config.slots if s.templateKey not in SHOT_TEMPLATES]
    if unknown:
        raise bad_request(f"Unknown shot template: {', '.join(unknown)}.")
    if len({s.templateKey for s in config.slots}) != len(config.slots):
        raise bad_request("Each shot template can only be used once per run.")
    needs_model = any(SHOT_TEMPLATES[s.templateKey]["task"] == "on-model" for s in config.slots)
    model = None
    if needs_model:
        if not config.modelId or not is_uuid(config.modelId):
            raise bad_request("Choose a model for on-model shots.")
        model = first(db().table("models").select("*").eq("id", config.modelId).limit(1).execute().data)
        if model is None:
            raise bad_request("That model isn't available.")
    for key in config.categoryOverrides:
        if normalize_category(key)[0] != key:
            raise bad_request(f"Unknown category override: {key}.")

    preset = preset_override or _load_preset_version(ctx, config.presetVersionId, str(workset["brand_id"]))

    rows = workset_item_rows(ctx, str(workset["id"]))
    product_ids = list({str(r["product_id"]) for r in rows})
    products = {
        str(p["id"]): p
        for p in (db().table("products").select("*").in_("id", product_ids).execute().data or [] if product_ids else [])
    }
    variants = (
        db().table("variants").select("*").in_("product_id", product_ids).eq("status", "active").execute().data or []
        if product_ids
        else []
    )
    variants_by_product: dict[str, list[dict]] = {}
    for v in variants:
        variants_by_product.setdefault(str(v["product_id"]), []).append(v)
    links = (
        db().table("source_asset_links").select("*").in_("product_id", product_ids).order("sort_order").execute().data or []
        if product_ids
        else []
    )
    assets = assets_by_id([str(l["source_asset_id"]) for l in links])
    overrides = {_item_key(o.productId, o.variantId): o for o in config.itemOverrides}

    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        product = products.get(str(row["product_id"]))
        if product is None:
            continue
        if row.get("variant_id"):
            chosen = [v for v in variants_by_product.get(str(product["id"]), []) if str(v["id"]) == str(row["variant_id"])]
            targets = chosen or [None]
        else:
            targets = variants_by_product.get(str(product["id"])) or [None]
        for variant in targets:
            key = _item_key(str(product["id"]), str(variant["id"]) if variant else None)
            if key in seen:
                continue
            seen.add(key)
            items.append({"product": product, "variant": variant})

    invalid: list[InvalidItem] = []
    warnings: list[str] = []
    plan: list[dict[str, Any]] = []
    preview: list[QuotePreviewItem] = []
    fallback_count = 0
    generation_credits = 0
    position = 0
    for item in items:
        product, variant = item["product"], item["variant"]
        product_id = str(product["id"])
        variant_id = str(variant["id"]) if variant else None
        title = product.get("title") or ""
        item_override = overrides.get(_item_key(product_id, variant_id)) or overrides.get(_item_key(product_id, None))
        if product.get("status") != "active":
            invalid.append(InvalidItem(productId=product_id, variantId=variant_id, title=title, reason="archived"))
            continue
        if item_override and item_override.exclude:
            invalid.append(InvalidItem(productId=product_id, variantId=variant_id, title=title, reason="excluded"))
            continue
        own = [l for l in links if str(l["product_id"]) == product_id and variant_id and str(l.get("variant_id")) == variant_id]
        uses_product_images = False
        if not own:
            own = [l for l in links if str(l["product_id"]) == product_id and not l.get("variant_id")]
            uses_product_images = bool(variant_id) and bool(own)
        sources = [assets[str(l["source_asset_id"])] for l in own if str(l["source_asset_id"]) in assets][:MAX_SOURCES_PER_SLOT]
        if not sources:
            invalid.append(InvalidItem(productId=product_id, variantId=variant_id, title=title, reason="no_images"))
            continue
        if uses_product_images:
            fallback_count += 1
        category = product.get("category") or "other"
        cat_override = config.categoryOverrides.get(category)
        item_slots = 0
        for spec in config.slots:
            if cat_override and spec.templateKey in cat_override.skipTemplates:
                continue
            template = SHOT_TEMPLATES[spec.templateKey]
            quality = spec.quality or config.defaultQuality
            aspect = (cat_override.aspect if cat_override and cat_override.aspect else None) or spec.aspect or config.defaultAspect or template["aspect"]
            direction = compose_direction(
                template,
                category,
                category_direction=cat_override.direction if cat_override else None,
                item_direction=item_override.direction if item_override else None,
            )
            for index in range(spec.outputs):
                plan.append(
                    {
                        "product_id": product_id,
                        "variant_id": variant_id,
                        "slot_key": spec.templateKey,
                        "output_index": index,
                        "position": position,
                        "resolved_config": {
                            "templateKey": spec.templateKey,
                            "templateName": template["name"],
                            "task": template["task"],
                            "aspect": aspect,
                            "quality": quality,
                            "category": category,
                            "title": title,
                            "sku": variant.get("sku") if variant else None,
                            "variantKey": variant.get("variant_key") if variant else None,
                            "attributes": (variant or {}).get("physical_attributes_json") or product.get("metadata_json") or {},
                            "direction": direction,
                            "exclusions": (config.negativeConstraints or "").strip(),
                            "sources": [
                                {"id": str(s["id"]), "key": s["storage_key"], "mime": s.get("mime"), "width": s.get("width"), "height": s.get("height")}
                                for s in sources
                            ],
                            "usesProductImages": uses_product_images,
                            "model": (
                                {
                                    "id": str(model["id"]),
                                    "slug": model.get("slug"),
                                    "name": model.get("name"),
                                    "plan": model.get("plan"),
                                    "gender": model.get("gender"),
                                    "imageUrl": model.get("image_url"),
                                }
                                if model and template["task"] == "on-model"
                                else None
                            ),
                            "preset": preset,
                            "creditCost": COST_PER_OUTPUT[quality],
                        },
                    }
                )
                position += 1
                item_slots += 1
                generation_credits += COST_PER_OUTPUT[quality]
        if len(preview) < 50:
            preview.append(
                QuotePreviewItem(
                    productId=product_id,
                    variantId=variant_id,
                    title=title,
                    category=category,
                    sku=variant.get("sku") if variant else None,
                    sourceCount=len(sources),
                    usesProductImages=uses_product_images,
                    slots=item_slots,
                )
            )
        if category == "other":
            warnings.append(f"'{title}' has no jewelry type, so framing may be off. Set its category first.")

    if fallback_count:
        warnings.append(
            f"{fallback_count} variant(s) have no own photos and will use the product's photos. "
            "Check they really look the same."
        )
    qc_credits = len(plan) * qc_cost_per_check() if config.qcEnabled else 0
    return {
        "workset": workset,
        "items": items,
        "plan": plan,
        "invalid": invalid,
        "warnings": warnings[:20],
        "preview": preview,
        "generation_credits": generation_credits,
        "qc_credits": qc_credits,
    }


def _load_preset_version(ctx: OrgContext, version_id: str | None, brand_id: str) -> dict[str, Any] | None:
    """Frozen snapshot of a published brand preset version (Phase 4)."""

    if not version_id:
        return None
    if not is_uuid(version_id):
        raise bad_request("Unknown preset version.")
    version = first(
        db().table("brand_preset_versions").select("*").eq("id", version_id).eq("org_id", ctx.org_id).limit(1).execute().data
    )
    if version is None or version.get("state") != "published":
        raise bad_request("Choose a published preset version.")
    preset = first(db().table("brand_presets").select("*").eq("id", version["preset_id"]).eq("org_id", ctx.org_id).limit(1).execute().data)
    if preset is None or str(preset.get("brand_id")) != str(brand_id) or preset.get("archived_at"):
        raise bad_request("That preset isn't available for this brand.")
    from .presets import compile_recipe

    recipe = version.get("recipe_json") or {}
    return {
        "presetId": str(preset["id"]),
        "presetName": preset.get("name"),
        "versionId": str(version["id"]),
        "version": version.get("version"),
        "recipe": recipe,
        "compiled": compile_recipe(recipe),
    }


def _quote(ctx: OrgContext, resolved: dict[str, Any]) -> Quote:
    max_slots = int(ctx.org.get("max_slots_per_run") or 1000)
    return Quote(
        items=len(resolved["items"]),
        validItems=len(resolved["items"]) - len(resolved["invalid"]),
        slots=len(resolved["plan"]),
        generationCredits=resolved["generation_credits"],
        qcCredits=resolved["qc_credits"],
        totalCredits=resolved["generation_credits"] + resolved["qc_credits"],
        balance=org_balance(ctx.org_id),
        maxSlotsPerRun=max_slots,
        invalidItems=resolved["invalid"][:200],
        warnings=resolved["warnings"],
        preview=resolved["preview"],
    )


@router.get("/orgs/{org_id}/shot-templates", response_model=ShotTemplateList)
def list_shot_templates(ctx: OrgContext = Depends(get_org_context)) -> ShotTemplateList:
    authorize(ctx, "batches.read")
    return ShotTemplateList(
        templates=[
            ShotTemplate(
                key=key,
                name=t["name"],
                description=t["description"],
                task=t["task"],
                aspect=t["aspect"],
                needsModel=t["task"] == "on-model",
            )
            for key, t in SHOT_TEMPLATES.items()
        ],
        qualities=dict(COST_PER_OUTPUT),
        qcCreditsPerCheck=qc_cost_per_check(),
    )


@router.post("/orgs/{org_id}/batches/quote", response_model=Quote)
def quote_batch(config: RunConfig, ctx: OrgContext = Depends(get_org_context)) -> Quote:
    authorize(ctx, "batches.run")
    return _quote(ctx, resolve_plan(ctx, config))


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------


def load_run(ctx: OrgContext, run_id: str) -> dict:
    if not is_uuid(run_id):
        raise not_found("Run not found")
    row = first(db().table("batch_runs").select("*").eq("id", run_id).eq("org_id", ctx.org_id).limit(1).execute().data)
    if row is None:
        raise not_found("Run not found")
    return row


def run_counts(run_id: str) -> RunCounts:
    rows = db().table("batch_slots").select("state,review_state").eq("run_id", run_id).execute().data or []
    counts = RunCounts(total=len(rows))
    for r in rows:
        state = r.get("state")
        if state in ("pending", "dispatching"):
            counts.pending += 1
        elif state == "generating":
            counts.generating += 1
        elif state == "qc_pending":
            counts.qcPending += 1
        elif state == "ready":
            counts.ready += 1
        elif state == "failed":
            counts.failed += 1
        elif state == "cancelled":
            counts.cancelled += 1
        if r.get("review_state") == "approved":
            counts.approved += 1
        elif r.get("review_state") == "rejected":
            counts.rejected += 1
    return counts


def run_ledger(run_id: str) -> dict[str, int]:
    rows = db().table("org_credit_ledger").select("kind,amount,units").eq("run_id", run_id).execute().data or []
    reserved = sum(-int(r["amount"]) for r in rows if r["kind"] == "reserve")
    consumed = sum(int(r.get("units") or 0) for r in rows if r["kind"] == "settle")
    released = sum(int(r["amount"]) for r in rows if r["kind"] == "release")
    return {"reserved": reserved, "consumed": consumed, "released": released}


def run_view(row: dict, counts: RunCounts | None = None, ledger: dict[str, int] | None = None) -> Run:
    counts = counts or run_counts(str(row["id"]))
    ledger = ledger or run_ledger(str(row["id"]))
    done = counts.ready + counts.failed + counts.cancelled
    config = row.get("config_snapshot") or {}
    return Run(
        id=str(row["id"]),
        brandId=str(row["brand_id"]),
        worksetId=str(row["workset_id"]) if row.get("workset_id") else None,
        name=row.get("name") or "",
        state=str(row["state"]),
        qcEnabled=bool(row.get("qc_enabled")),
        reservedCredits=ledger["reserved"],
        consumedCredits=ledger["consumed"],
        counts=counts,
        # Progress counts finished slots, not attempts.
        progress=(done / counts.total) if counts.total else 0.0,
        requestedBy=str(row["requested_by"]) if row.get("requested_by") else None,
        createdAt=row.get("created_at"),
        completedAt=row.get("completed_at"),
        config={
            k: v
            for k, v in config.items()
            if k in {"slots", "defaultQuality", "defaultAspect", "modelId", "presetVersionId", "qcEnabled", "worksetName", "presetName", "purpose"}
        },
    )


@router.post("/orgs/{org_id}/batches", response_model=Run, status_code=status.HTTP_201_CREATED)
def launch_batch(payload: LaunchPayload, request: Request, ctx: OrgContext = Depends(get_org_context)) -> Run:
    authorize(ctx, "batches.run")
    return create_run(ctx, payload, request=request)


def create_run(
    ctx: OrgContext,
    payload: LaunchPayload,
    *,
    request: Request | None = None,
    preset_override: dict[str, Any] | None = None,
    purpose: str = "batch",
) -> Run:
    """Reserve credits, freeze the plan into slots and queue the run."""

    existing = first(
        db().table("batch_runs").select("*").eq("org_id", ctx.org_id).eq("idempotency_key", payload.idempotencyKey).limit(1).execute().data
    )
    if existing:
        return run_view(existing)
    resolved = resolve_plan(ctx, payload, preset_override=preset_override)
    plan = resolved["plan"]
    if not plan:
        raise conflict("Nothing to generate: no items with images in this collection.", "empty_run")
    max_slots = int(ctx.org.get("max_slots_per_run") or 1000)
    if len(plan) > max_slots:
        raise conflict(f"This run has {len(plan)} images; the limit is {max_slots}.", "run_too_large")
    total = resolved["generation_credits"] + resolved["qc_credits"]
    run_id = new_id()
    config = payload.model_dump(exclude={"idempotencyKey", "name"})
    config["worksetName"] = resolved["workset"].get("name")
    config["purpose"] = purpose
    if plan and plan[0]["resolved_config"].get("preset"):
        config["presetName"] = plan[0]["resolved_config"]["preset"].get("presetName")
    run = {
        "id": run_id,
        "org_id": ctx.org_id,
        "brand_id": str(resolved["workset"]["brand_id"]),
        "workset_id": str(resolved["workset"]["id"]),
        "preset_version_id": (preset_override or {}).get("versionId") or payload.presetVersionId,
        "name": payload.name.strip(),
        "state": "queued",
        "config_snapshot": config,
        "quote_json": {"slots": len(plan), "generationCredits": resolved["generation_credits"], "qcCredits": resolved["qc_credits"]},
        "qc_enabled": payload.qcEnabled,
        "reserved_credits": total,
        "requested_by": ctx.user.id,
        "idempotency_key": payload.idempotencyKey,
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }
    # Reserve first: no run exists unless its budget is held.
    charge_org(ctx, op_key=f"run:{run_id}:reserve", amount=total, category="batch", run_id=run_id, note=payload.name[:200])
    try:
        db().table("batch_runs").insert(run).execute()
    except Exception:
        # Lost an idempotency race or failed: give the reservation back.
        ledger_apply(ctx.org_id, op_key=f"run:{run_id}:reserve:rollback", kind="release", amount=total, run_id=run_id)
        winner = first(
            db().table("batch_runs").select("*").eq("org_id", ctx.org_id).eq("idempotency_key", payload.idempotencyKey).limit(1).execute().data
        )
        if winner:
            return run_view(winner)
        raise
    slot_rows = [
        {
            "id": new_id(),
            "org_id": ctx.org_id,
            "run_id": run_id,
            "product_id": s["product_id"],
            "variant_id": s["variant_id"],
            "slot_key": s["slot_key"],
            "output_index": s["output_index"],
            "position": s["position"],
            "resolved_config": s["resolved_config"],
            "state": "pending",
            "review_state": "pending",
            "attempts": 0,
            "charged": False,
            "created_at": now_iso(),
            "updated_at": now_iso(),
        }
        for s in plan
    ]
    try:
        for start in range(0, len(slot_rows), 200):
            db().table("batch_slots").insert(slot_rows[start : start + 200]).execute()
    except Exception:
        logger.exception("Failed to create slots for run %s", run_id)
        db().table("batch_slots").delete().eq("run_id", run_id).execute()
        db().table("batch_runs").update({"state": "failed", "updated_at": now_iso(), "completed_at": now_iso()}).eq("id", run_id).execute()
        ledger_apply(ctx.org_id, op_key=f"run:{run_id}:reserve:rollback", kind="release", amount=total, run_id=run_id)
        raise
    audit(
        ctx,
        "batch.launched",
        "batch_run",
        run_id,
        brand_id=run["brand_id"],
        change={"slots": len(plan), "credits": total, "name": run["name"]},
        request=request,
    )
    return run_view(run, RunCounts(total=len(slot_rows), pending=len(slot_rows)), {"reserved": total, "consumed": 0, "released": 0})


@router.get("/orgs/{org_id}/batches", response_model=RunListResponse)
def list_runs(
    ctx: OrgContext = Depends(get_org_context),
    state: str | None = None,
    limit: int = Query(50, ge=1, le=200),
) -> RunListResponse:
    authorize(ctx, "batches.read")
    query = db().table("batch_runs").select("*").eq("org_id", ctx.org_id)
    if state:
        query = query.eq("state", state)
    rows = query.order("created_at", desc=True).limit(limit).execute().data or []
    covers = run_covers([str(r["id"]) for r in rows])
    return RunListResponse(runs=[run_view(r).model_copy(update={"coverUrls": covers.get(str(r["id"]), [])}) for r in rows])


def run_covers(run_ids: list[str], per_run: int = 4) -> dict[str, list[str]]:
    """Latest output thumbnails per run (signed URLs are cached)."""

    out: dict[str, list[str]] = {}
    for run_id in run_ids:
        rows = (
            db()
            .table("generated_assets")
            .select("storage_key,created_at")
            .eq("run_id", run_id)
            .order("created_at", desc=True)
            .limit(per_run)
            .execute()
            .data
            or []
        )
        out[run_id] = [u for u in (storage.read_url(r["storage_key"]) for r in rows) if u]
    return out


@router.get("/orgs/{org_id}/batches/{run_id}", response_model=Run)
def get_run(run_id: str, ctx: OrgContext = Depends(get_org_context)) -> Run:
    authorize(ctx, "batches.read")
    return run_view(load_run(ctx, run_id))


def slot_views(rows: list[dict], *, with_sources: bool = False) -> list[SlotView]:
    asset_ids = [str(r["current_asset_id"]) for r in rows if r.get("current_asset_id")]
    gen_assets = {
        str(a["id"]): a
        for a in (db().table("generated_assets").select("*").in_("id", asset_ids).execute().data or [] if asset_ids else [])
    }
    qc_rows = (
        db().table("qc_evaluations").select("*").in_("asset_id", asset_ids).execute().data or [] if asset_ids else []
    )
    qc_by_asset = {str(q["asset_id"]): q for q in qc_rows}
    out = []
    for r in rows:
        cfg = r.get("resolved_config") or {}
        asset = gen_assets.get(str(r.get("current_asset_id"))) if r.get("current_asset_id") else None
        qc = qc_by_asset.get(str(asset["id"])) if asset else None
        findings = [QcFinding(**f) for f in ((qc or {}).get("findings_json") or []) if isinstance(f, dict) and "check" in f]
        out.append(
            SlotView(
                id=str(r["id"]),
                productId=str(r["product_id"]),
                variantId=str(r["variant_id"]) if r.get("variant_id") else None,
                title=cfg.get("title") or "",
                category=cfg.get("category") or "other",
                sku=cfg.get("sku"),
                templateKey=r.get("slot_key") or "",
                templateName=cfg.get("templateName") or r.get("slot_key") or "",
                outputIndex=int(r.get("output_index") or 0),
                state=str(r["state"]),
                reviewState=str(r.get("review_state") or "pending"),
                attempts=int(r.get("attempts") or 0),
                errorCode=r.get("error_code"),
                assetId=str(asset["id"]) if asset else None,
                assetUrl=storage.read_url(asset["storage_key"]) if asset else None,
                sourceUrls=[u for u in (storage.read_url(s["key"]) for s in cfg.get("sources") or []) if u] if with_sources else [],
                qcStatus=(qc or {}).get("decision"),
                qcFindings=findings,
                regenerateNotes=r.get("regenerate_notes"),
            )
        )
    return out


@router.get("/orgs/{org_id}/batches/{run_id}/slots", response_model=SlotListResponse)
def list_slots(
    run_id: str,
    ctx: OrgContext = Depends(get_org_context),
    state: str | None = None,
    review: str | None = None,
    offset: int = Query(0, ge=0),
    limit: int = Query(60, ge=1, le=200),
) -> SlotListResponse:
    authorize(ctx, "batches.read")
    run = load_run(ctx, run_id)
    query = db().table("batch_slots").select("*").eq("run_id", run["id"]).eq("org_id", ctx.org_id)
    if state:
        query = query.in_("state", ["pending", "dispatching"] if state == "pending" else [state])
    if review:
        query = query.eq("review_state", review)
    rows = query.order("position").execute().data or []
    total = len(rows)
    page = rows[offset : offset + limit]
    return SlotListResponse(
        # Source photos are only needed in the review panel (GET /slots/{id}).
        slots=slot_views(page, with_sources=False),
        total=total,
        nextOffset=offset + limit if offset + limit < total else None,
    )


@router.post("/orgs/{org_id}/batches/{run_id}/pause", response_model=Run)
def pause_run(run_id: str, request: Request, ctx: OrgContext = Depends(get_org_context)) -> Run:
    authorize(ctx, "batches.control")
    run = load_run(ctx, run_id)
    if run["state"] not in ("queued", "running"):
        raise conflict("Only queued or running runs can be paused.", "invalid_state")
    db().table("batch_runs").update({"state": "paused", "updated_at": now_iso()}).eq("id", run["id"]).execute()
    audit(ctx, "batch.paused", "batch_run", str(run["id"]), request=request)
    return run_view({**run, "state": "paused"})


@router.post("/orgs/{org_id}/batches/{run_id}/resume", response_model=Run)
def resume_run(run_id: str, request: Request, ctx: OrgContext = Depends(get_org_context)) -> Run:
    authorize(ctx, "batches.control")
    run = load_run(ctx, run_id)
    if run["state"] != "paused":
        raise conflict("Only paused runs can be resumed.", "invalid_state")
    db().table("batch_runs").update({"state": "running", "updated_at": now_iso()}).eq("id", run["id"]).execute()
    audit(ctx, "batch.resumed", "batch_run", str(run["id"]), request=request)
    from .engine import refresh_run_state

    refresh_run_state(str(run["id"]))
    return run_view(load_run(ctx, run_id))


@router.post("/orgs/{org_id}/batches/{run_id}/cancel", response_model=Run)
def cancel_run(run_id: str, request: Request, ctx: OrgContext = Depends(get_org_context)) -> Run:
    authorize(ctx, "batches.control")
    run = load_run(ctx, run_id)
    if run["state"] in TERMINAL_RUN_STATES or run["state"] == "cancelling":
        raise conflict("This run has already finished.", "invalid_state")
    # Mark the request first, then stop unstarted work; in-flight work settles.
    db().table("batch_runs").update({"state": "cancelling", "updated_at": now_iso()}).eq("id", run["id"]).execute()
    db().table("batch_slots").update({"state": "cancelled", "error_code": "cancelled", "updated_at": now_iso()}).eq(
        "run_id", run["id"]
    ).eq("state", "pending").execute()
    audit(ctx, "batch.cancelled", "batch_run", str(run["id"]), request=request)
    from .engine import refresh_run_state

    refresh_run_state(str(run["id"]))
    return run_view(load_run(ctx, run_id))


# ---------------------------------------------------------------------------
# Export (approved assets only)
# ---------------------------------------------------------------------------


def _safe_name(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-.")
    return cleaned[:80] or "item"


def build_export(export_id: str, org_id: str, run_id: str, slot_ids: list[str] | None) -> None:
    try:
        query = db().table("batch_slots").select("*").eq("run_id", run_id).eq("org_id", org_id).eq("review_state", "approved")
        rows = query.order("position").execute().data or []
        if slot_ids is not None:
            wanted = set(slot_ids)
            rows = [r for r in rows if str(r["id"]) in wanted]
        asset_ids = [str(r["current_asset_id"]) for r in rows if r.get("current_asset_id")]
        assets = {
            str(a["id"]): a
            for a in (db().table("generated_assets").select("*").in_("id", asset_ids).execute().data or [] if asset_ids else [])
        }
        buffer = io.BytesIO()
        manifest: list[dict[str, Any]] = []
        used: set[str] = set()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
            for r in rows:
                asset = assets.get(str(r.get("current_asset_id")))
                if asset is None or str(asset.get("org_id")) != org_id:
                    continue
                cfg = r.get("resolved_config") or {}
                stem = _safe_name(cfg.get("sku") or cfg.get("title") or str(r["product_id"]))
                name = f"{stem}_{_safe_name(r['slot_key'])}_{int(r.get('output_index') or 0) + 1}.png"
                counter = 2
                while name in used:
                    name = f"{stem}_{_safe_name(r['slot_key'])}_{int(r.get('output_index') or 0) + 1}-{counter}.png"
                    counter += 1
                used.add(name)
                archive.writestr(name, storage.store().get(asset["storage_key"]))
                manifest.append(
                    {
                        "file": name,
                        "product_id": str(r["product_id"]),
                        "variant_id": str(r["variant_id"]) if r.get("variant_id") else "",
                        "sku": cfg.get("sku") or "",
                        "title": cfg.get("title") or "",
                        "slot": r["slot_key"],
                        "output_index": int(r.get("output_index") or 0),
                        "asset_id": str(asset["id"]),
                        "review_state": r.get("review_state"),
                        "sha256": asset.get("sha256"),
                    }
                )
            if manifest:
                csv_buffer = io.StringIO()
                writer = csv.DictWriter(csv_buffer, fieldnames=list(manifest[0].keys()))
                writer.writeheader()
                writer.writerows(manifest)
                archive.writestr("manifest.csv", csv_buffer.getvalue())
            archive.writestr("manifest.json", json.dumps(manifest, indent=1))
        key = storage.org_key(org_id, "exports", f"{export_id}.zip")
        storage.store().put(key, buffer.getvalue(), "application/zip")
        db().table("exports").update(
            {"state": "completed", "storage_key": key, "item_count": len(manifest), "updated_at": now_iso()}
        ).eq("id", export_id).execute()
    except Exception:
        logger.exception("Export %s failed", export_id)
        db().table("exports").update({"state": "failed", "error": "The export failed. Try again.", "updated_at": now_iso()}).eq(
            "id", export_id
        ).execute()


def _export_view(row: dict, run_name: str | None = None) -> ExportView:
    url = None
    if row.get("state") == "completed" and row.get("storage_key"):
        url = storage.read_url(row["storage_key"], seconds=600, filename=f"{_safe_name(run_name or 'gemzy-export')}.zip")
    return ExportView(
        id=str(row["id"]),
        runId=str(row["run_id"]),
        state=str(row["state"]),
        itemCount=int(row.get("item_count") or 0),
        downloadUrl=url,
        error=row.get("error"),
        createdAt=row.get("created_at"),
    )


@router.post("/orgs/{org_id}/exports", response_model=ExportView, status_code=status.HTTP_202_ACCEPTED)
def create_export(
    payload: ExportPayload, background: BackgroundTasks, request: Request, ctx: OrgContext = Depends(get_org_context)
) -> ExportView:
    authorize(ctx, "assets.download")
    run = load_run(ctx, payload.runId)
    counts = run_counts(str(run["id"]))
    if counts.approved == 0:
        raise conflict("Approve at least one image before exporting.", "nothing_approved")
    row = {
        "id": new_id(),
        "org_id": ctx.org_id,
        "run_id": str(run["id"]),
        "state": "processing",
        "item_count": 0,
        "requested_by": ctx.user.id,
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }
    db().table("exports").insert(row).execute()
    background.add_task(build_export, row["id"], ctx.org_id, str(run["id"]), payload.slotIds)
    audit(ctx, "assets.exported", "batch_run", str(run["id"]), change={"exportId": row["id"]}, request=request)
    return _export_view(row)


@router.get("/orgs/{org_id}/exports/{export_id}", response_model=ExportView)
def get_export(export_id: str, ctx: OrgContext = Depends(get_org_context)) -> ExportView:
    authorize(ctx, "assets.download")
    if not is_uuid(export_id):
        raise not_found("Export not found")
    row = first(db().table("exports").select("*").eq("id", export_id).eq("org_id", ctx.org_id).limit(1).execute().data)
    if row is None:
        raise not_found("Export not found")
    run = first(db().table("batch_runs").select("name").eq("id", row["run_id"]).limit(1).execute().data) or {}
    return _export_view(row, run.get("name"))
