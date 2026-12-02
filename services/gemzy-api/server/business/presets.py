"""Brand presets (Phase 4): a structured, versioned visual recipe.

The recipe compiles into prompt text that sits *below* product fidelity, slot
requirements and reviewer notes (see engine.creative_direction). Published
versions are immutable; a run freezes the exact version it used.
"""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import os
import re
import uuid
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Depends, File, Request, UploadFile, status
from PIL import Image
from pydantic import BaseModel, Field

from . import storage
from .batch import SHOT_TEMPLATES, LaunchPayload, Run, SlotSpec, create_run
from .catalog import CATEGORIES, InvalidImage, WorksetItemRef, _add_items, _validate_refs, validate_image
from .core import (
    OrgContext,
    audit,
    authorize,
    bad_request,
    conflict,
    db,
    first,
    get_org_context,
    is_uuid,
    load_brand,
    new_id,
    not_found,
    now_iso,
    require_business_api,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/business/v1", tags=["business"], dependencies=[Depends(require_business_api)])

_TEXT = 400


class Lighting(BaseModel):
    direction: str | None = Field(default=None, max_length=_TEXT)
    softness: str | None = Field(default=None, max_length=_TEXT)
    temperature: str | None = Field(default=None, max_length=_TEXT)


class ModelDirection(BaseModel):
    persona: str | None = Field(default=None, max_length=_TEXT)
    wardrobe: str | None = Field(default=None, max_length=_TEXT)
    styling: str | None = Field(default=None, max_length=_TEXT)


class CategoryLook(BaseModel):
    framing: str | None = Field(default=None, max_length=_TEXT)
    background: str | None = Field(default=None, max_length=_TEXT)
    notes: str | None = Field(default=None, max_length=_TEXT)


_HEX = r"^#[0-9A-Fa-f]{6}$"


class Recipe(BaseModel):
    palette: str | None = Field(default=None, max_length=_TEXT)
    # Key brand colours as #RRGGBB swatches (optional, max 8).
    paletteColors: list[Annotated[str, Field(pattern=_HEX)]] = Field(default_factory=list, max_length=8)
    background: str | None = Field(default=None, max_length=_TEXT)
    surfaces: str | None = Field(default=None, max_length=_TEXT)
    lighting: Lighting = Field(default_factory=Lighting)
    framing: str | None = Field(default=None, max_length=_TEXT)
    depthOfField: str | None = Field(default=None, max_length=_TEXT)
    lens: str | None = Field(default=None, max_length=_TEXT)
    composition: str | None = Field(default=None, max_length=_TEXT)
    model: ModelDirection = Field(default_factory=ModelDirection)
    postProcessing: str | None = Field(default=None, max_length=_TEXT)
    mood: str | None = Field(default=None, max_length=_TEXT)
    notes: str | None = Field(default=None, max_length=1200)
    exclusions: list[str] = Field(default_factory=list, max_length=30)
    categories: dict[str, CategoryLook] = Field(default_factory=dict)


def _clean(text: str | None) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def compile_recipe(recipe: dict[str, Any] | Recipe) -> dict[str, Any]:
    """Recipe -> {direction, exclusions, byCategory} prompt text."""

    r = recipe if isinstance(recipe, Recipe) else Recipe(**(recipe or {}))
    lines: list[str] = []

    def add(label: str, value: str | None) -> None:
        if _clean(value):
            lines.append(f"{label}: {_clean(value)}")

    add("Mood", r.mood)
    add("Palette", r.palette)
    add("Key colours", ", ".join(c.upper() for c in r.paletteColors))
    add("Background", r.background)
    add("Surfaces and materials", r.surfaces)
    light = ", ".join(_clean(v) for v in (r.lighting.direction, r.lighting.softness, r.lighting.temperature) if _clean(v))
    add("Lighting", light)
    add("Framing", r.framing)
    add("Composition", r.composition)
    add("Depth of field", r.depthOfField)
    add("Lens", r.lens)
    model = "; ".join(_clean(v) for v in (r.model.persona, r.model.wardrobe, r.model.styling) if _clean(v))
    add("Model (on-model shots only)", model)
    add("Post-processing", r.postProcessing)
    add("Notes", r.notes)
    by_category: dict[str, str] = {}
    for category, look in r.categories.items():
        if category not in CATEGORIES:
            continue
        parts = [f"{label}: {_clean(v)}" for label, v in (("Framing", look.framing), ("Background", look.background), ("Notes", look.notes)) if _clean(v)]
        if parts:
            by_category[category] = "; ".join(parts)
    exclusions = ", ".join(_clean(e) for e in r.exclusions if _clean(e))
    return {"direction": "\n".join(lines), "exclusions": exclusions, "byCategory": by_category}


def recipe_from_public_style(style: dict[str, Any]) -> Recipe:
    notes = _clean(style.get("creative_direction"))
    exclusions = [e.strip() for e in str(style.get("creative_exclusions") or "").split(",") if e.strip()]
    return Recipe(notes=notes[:1200] or None, exclusions=exclusions[:30])


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class PresetVersion(BaseModel):
    id: str
    version: int
    state: str
    recipe: Recipe
    revision: int
    createdAt: str | None = None
    publishedAt: str | None = None


class Preset(BaseModel):
    id: str
    brandId: str
    name: str
    description: str | None = None
    archived: bool
    currentVersionId: str | None = None
    currentVersion: int | None = None
    hasDraft: bool
    updatedAt: str | None = None
    # Card art for lists: first mood-board images and the latest palette swatches.
    coverUrls: list[str] = Field(default_factory=list)
    paletteColors: list[str] = Field(default_factory=list)


class PresetReference(BaseModel):
    id: str
    url: str | None = None
    width: int | None = None
    height: int | None = None


class PresetDetail(Preset):
    versions: list[PresetVersion]
    compiledPreview: dict[str, Any] = Field(default_factory=dict)
    references: list[PresetReference] = Field(default_factory=list)


class ExtractResponse(BaseModel):
    available: bool
    # Suggested recipe from the mood board (not saved; the editor applies it).
    recipe: Recipe | None = None
    summary: str = ""


class PreviewImage(BaseModel):
    slotId: str
    productTitle: str
    state: str
    url: str | None = None


class PresetPreviewRun(BaseModel):
    runId: str
    version: int | None = None
    draft: bool = False
    state: str
    templateName: str | None = None
    createdAt: str | None = None
    images: list[PreviewImage] = Field(default_factory=list)


class PresetPreviewList(BaseModel):
    previews: list[PresetPreviewRun]


class PresetListResponse(BaseModel):
    presets: list[Preset]


class PublicPreset(BaseModel):
    id: str
    name: str
    taskKey: str
    previewUrl: str | None = None


class PublicPresetListResponse(BaseModel):
    presets: list[PublicPreset]


class CreatePresetPayload(BaseModel):
    brandId: str | None = None
    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    fromPublicPresetId: str | None = None
    recipe: Recipe | None = None


class UpdatePresetPayload(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    archived: bool | None = None


class SaveDraftPayload(BaseModel):
    recipe: Recipe
    revision: int | None = None


class DuplicatePayload(BaseModel):
    name: str = Field(min_length=1, max_length=120)


class PreviewPayload(BaseModel):
    items: list[WorksetItemRef] = Field(min_length=1, max_length=3)
    templateKey: str = "hero"
    modelId: str | None = None
    quality: str = "1080p"
    idempotencyKey: str = Field(min_length=8, max_length=120)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _load_preset(ctx: OrgContext, preset_id: str) -> dict:
    if not is_uuid(preset_id):
        raise not_found("Preset not found")
    row = first(db().table("brand_presets").select("*").eq("id", preset_id).eq("org_id", ctx.org_id).limit(1).execute().data)
    if row is None:
        raise not_found("Preset not found")
    return row


def _versions(preset_id: str) -> list[dict]:
    return db().table("brand_preset_versions").select("*").eq("preset_id", preset_id).order("version", desc=True).execute().data or []


def _version_view(v: dict) -> PresetVersion:
    return PresetVersion(
        id=str(v["id"]),
        version=int(v["version"]),
        state=str(v["state"]),
        recipe=Recipe(**(v.get("recipe_json") or {})),
        revision=int(v.get("revision") or 1),
        createdAt=v.get("created_at"),
        publishedAt=v.get("published_at"),
    )


def _preset_view(row: dict, versions: list[dict]) -> Preset:
    current = next((v for v in versions if str(v["id"]) == str(row.get("current_version_id"))), None)
    latest = max(versions, key=lambda v: int(v.get("version") or 0)) if versions else None
    colors = ((latest or {}).get("recipe_json") or {}).get("paletteColors") or []
    return Preset(
        id=str(row["id"]),
        brandId=str(row["brand_id"]),
        name=row.get("name") or "",
        description=row.get("description"),
        archived=bool(row.get("archived_at")),
        currentVersionId=str(current["id"]) if current else None,
        currentVersion=int(current["version"]) if current else None,
        hasDraft=any(v["state"] == "draft" for v in versions),
        updatedAt=row.get("updated_at"),
        coverUrls=[u for u in (storage.read_url(r["key"]) for r in _references(row)[:4]) if u],
        paletteColors=[c for c in colors if isinstance(c, str)][:8],
    )


def _detail(row: dict) -> PresetDetail:
    versions = _versions(str(row["id"]))
    latest = versions[0] if versions else None
    return PresetDetail(
        **_preset_view(row, versions).model_dump(),
        versions=[_version_view(v) for v in versions],
        compiledPreview=compile_recipe(latest.get("recipe_json") or {}) if latest else {},
        references=[
            PresetReference(id=str(ref["id"]), url=storage.read_url(ref["key"]), width=ref.get("width"), height=ref.get("height"))
            for ref in _references(row)
        ],
    )


def _references(row: dict) -> list[dict]:
    refs = row.get("references_json") or []
    return [r for r in refs if isinstance(r, dict) and r.get("id") and r.get("key")]


def _draft(preset_id: str) -> dict | None:
    return first(db().table("brand_preset_versions").select("*").eq("preset_id", preset_id).eq("state", "draft").limit(1).execute().data)


def _insert_version(ctx: OrgContext, preset_id: str, version: int, recipe: Recipe) -> dict:
    row = {
        "id": new_id(),
        "org_id": ctx.org_id,
        "preset_id": preset_id,
        "version": version,
        "state": "draft",
        "recipe_json": recipe.model_dump(),
        "revision": 1,
        "created_by": ctx.user.id,
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }
    db().table("brand_preset_versions").insert(row).execute()
    return row


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.get("/orgs/{org_id}/presets/public", response_model=PublicPresetListResponse)
def list_public_presets(ctx: OrgContext = Depends(get_org_context)) -> PublicPresetListResponse:
    authorize(ctx, "presets.read")
    rows = (
        db().table("creation_look_presets").select("*").eq("is_active", True).order("sort_order").limit(200).execute().data or []
    )
    return PublicPresetListResponse(
        presets=[
            PublicPreset(id=str(r["id"]), name=r.get("name") or "", taskKey=r.get("task_key") or "", previewUrl=r.get("preview_url"))
            for r in rows
        ]
    )


@router.get("/orgs/{org_id}/presets", response_model=PresetListResponse)
def list_presets(ctx: OrgContext = Depends(get_org_context), brandId: str | None = None, includeArchived: bool = False) -> PresetListResponse:
    authorize(ctx, "presets.read")
    query = db().table("brand_presets").select("*").eq("org_id", ctx.org_id)
    if brandId:
        query = query.eq("brand_id", load_brand(ctx, brandId)["id"])
    if not includeArchived:
        query = query.is_("archived_at", "null")
    rows = query.order("updated_at", desc=True).execute().data or []
    ids = [str(r["id"]) for r in rows]
    versions = db().table("brand_preset_versions").select("*").in_("preset_id", ids).execute().data or [] if ids else []
    by_preset: dict[str, list[dict]] = {}
    for v in versions:
        by_preset.setdefault(str(v["preset_id"]), []).append(v)
    return PresetListResponse(presets=[_preset_view(r, by_preset.get(str(r["id"]), [])) for r in rows])


@router.post("/orgs/{org_id}/presets", response_model=PresetDetail, status_code=status.HTTP_201_CREATED)
def create_preset(payload: CreatePresetPayload, request: Request, ctx: OrgContext = Depends(get_org_context)) -> PresetDetail:
    authorize(ctx, "presets.manage")
    brand = load_brand(ctx, payload.brandId)
    recipe = payload.recipe or Recipe()
    base_id = None
    if payload.fromPublicPresetId:
        if not is_uuid(payload.fromPublicPresetId):
            raise bad_request("Unknown Gemzy preset.")
        public = first(
            db().table("creation_look_presets").select("*").eq("id", payload.fromPublicPresetId).eq("is_active", True).limit(1).execute().data
        )
        if public is None:
            raise bad_request("Unknown Gemzy preset.")
        base_id = str(public["id"])
        if payload.recipe is None:
            recipe = recipe_from_public_style(public.get("style") or {})
    row = {
        "id": new_id(),
        "org_id": ctx.org_id,
        "brand_id": brand["id"],
        "name": payload.name.strip(),
        "description": (payload.description or "").strip() or None,
        "base_public_preset_id": base_id,
        "current_version_id": None,
        "archived_at": None,
        "created_by": ctx.user.id,
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }
    db().table("brand_presets").insert(row).execute()
    _insert_version(ctx, row["id"], 1, recipe)
    audit(ctx, "preset.created", "brand_preset", row["id"], brand_id=str(brand["id"]), change={"name": row["name"]}, request=request)
    return _detail(row)


@router.get("/orgs/{org_id}/presets/{preset_id}", response_model=PresetDetail)
def get_preset(preset_id: str, ctx: OrgContext = Depends(get_org_context)) -> PresetDetail:
    authorize(ctx, "presets.read")
    return _detail(_load_preset(ctx, preset_id))


@router.patch("/orgs/{org_id}/presets/{preset_id}", response_model=PresetDetail)
def update_preset(preset_id: str, payload: UpdatePresetPayload, request: Request, ctx: OrgContext = Depends(get_org_context)) -> PresetDetail:
    authorize(ctx, "presets.manage")
    row = _load_preset(ctx, preset_id)
    changes: dict[str, Any] = {}
    if payload.name is not None:
        changes["name"] = payload.name.strip()
    if payload.description is not None:
        changes["description"] = payload.description.strip() or None
    if payload.archived is not None:
        # Archive stops new selection; past runs keep their frozen snapshot.
        changes["archived_at"] = (row.get("archived_at") or now_iso()) if payload.archived else None
    if changes:
        changes["updated_at"] = now_iso()
        db().table("brand_presets").update(changes).eq("id", row["id"]).eq("org_id", ctx.org_id).execute()
        audit(ctx, "preset.updated", "brand_preset", str(row["id"]), change=changes, request=request)
    return _detail({**row, **changes})


@router.put("/orgs/{org_id}/presets/{preset_id}/draft", response_model=PresetDetail)
def save_draft(preset_id: str, payload: SaveDraftPayload, ctx: OrgContext = Depends(get_org_context)) -> PresetDetail:
    """Edit the draft (creating version N+1 if only published versions exist)."""

    authorize(ctx, "presets.manage")
    row = _load_preset(ctx, preset_id)
    draft = _draft(str(row["id"]))
    if draft is None:
        versions = _versions(str(row["id"]))
        next_version = (int(versions[0]["version"]) + 1) if versions else 1
        _insert_version(ctx, str(row["id"]), next_version, payload.recipe)
    else:
        if payload.revision is not None and int(payload.revision) != int(draft.get("revision") or 1):
            raise conflict("Someone else changed this draft. Reload to see their changes.", "stale_revision")
        resp = (
            db()
            .table("brand_preset_versions")
            .update(
                {"recipe_json": payload.recipe.model_dump(), "revision": int(draft.get("revision") or 1) + 1, "updated_at": now_iso()},
                count="exact",
            )
            .eq("id", draft["id"])
            .eq("state", "draft")
            .eq("revision", int(draft.get("revision") or 1))
            .execute()
        )
        if not resp.count:
            raise conflict("Someone else changed this draft. Reload to see their changes.", "stale_revision")
    db().table("brand_presets").update({"updated_at": now_iso()}).eq("id", row["id"]).execute()
    return _detail(row)


@router.post("/orgs/{org_id}/presets/{preset_id}/publish", response_model=PresetDetail)
def publish_preset(preset_id: str, request: Request, ctx: OrgContext = Depends(get_org_context)) -> PresetDetail:
    authorize(ctx, "presets.manage")
    row = _load_preset(ctx, preset_id)
    draft = _draft(str(row["id"]))
    if draft is None:
        raise conflict("There are no unpublished changes.", "no_draft")
    resp = (
        db()
        .table("brand_preset_versions")
        .update({"state": "published", "published_at": now_iso(), "updated_at": now_iso()}, count="exact")
        .eq("id", draft["id"])
        .eq("state", "draft")
        .execute()
    )
    if not resp.count:
        raise conflict("This draft was already published.", "no_draft")
    db().table("brand_presets").update({"current_version_id": draft["id"], "updated_at": now_iso()}).eq("id", row["id"]).execute()
    audit(ctx, "preset.published", "brand_preset", str(row["id"]), change={"version": draft["version"]}, request=request)
    return _detail({**row, "current_version_id": draft["id"]})


@router.post("/orgs/{org_id}/presets/{preset_id}/duplicate", response_model=PresetDetail, status_code=status.HTTP_201_CREATED)
def duplicate_preset(preset_id: str, payload: DuplicatePayload, request: Request, ctx: OrgContext = Depends(get_org_context)) -> PresetDetail:
    authorize(ctx, "presets.manage")
    row = _load_preset(ctx, preset_id)
    versions = _versions(str(row["id"]))
    source = versions[0] if versions else None
    return create_preset(
        CreatePresetPayload(
            brandId=str(row["brand_id"]),
            name=payload.name,
            description=row.get("description"),
            recipe=Recipe(**(source.get("recipe_json") or {})) if source else Recipe(),
        ),
        request,
        ctx,
    )


@router.post("/orgs/{org_id}/presets/{preset_id}/preview", response_model=Run, status_code=status.HTTP_201_CREATED)
def preview_preset(preset_id: str, payload: PreviewPayload, request: Request, ctx: OrgContext = Depends(get_org_context)) -> Run:
    """Try the latest (draft or published) recipe on up to 3 of the brand's own
    products. Runs as a small, normally-charged batch run."""

    authorize(ctx, "presets.manage")
    authorize(ctx, "batches.run")
    row = _load_preset(ctx, preset_id)
    if payload.templateKey not in SHOT_TEMPLATES:
        raise bad_request("Unknown shot template.")
    if payload.quality not in ("1080p", "2K", "4K"):
        raise bad_request("Unknown quality.")
    versions = _versions(str(row["id"]))
    if not versions:
        raise conflict("Save the recipe first.", "no_version")
    latest = versions[0]
    refs = _validate_refs(ctx, str(row["brand_id"]), payload.items)
    existing = first(
        db().table("batch_runs").select("id").eq("org_id", ctx.org_id).eq("idempotency_key", payload.idempotencyKey).limit(1).execute().data
    )
    workset_id = None
    if existing is None:
        workset = {
            "id": new_id(),
            "org_id": ctx.org_id,
            "brand_id": row["brand_id"],
            "name": f"Preview: {row.get('name') or 'preset'}"[:200],
            # Hidden from the collections list.
            "archived_at": now_iso(),
            "created_by": ctx.user.id,
            "created_at": now_iso(),
            "updated_at": now_iso(),
        }
        db().table("worksets").insert(workset).execute()
        _add_items(ctx, workset, refs)
        workset_id = workset["id"]
    snapshot = {
        "presetId": str(row["id"]),
        "presetName": row.get("name"),
        "versionId": str(latest["id"]),
        "version": latest.get("version"),
        "recipe": latest.get("recipe_json") or {},
        "compiled": compile_recipe(latest.get("recipe_json") or {}),
        "draft": latest.get("state") == "draft",
    }
    launch = LaunchPayload(
        worksetId=workset_id or str(uuid.uuid4()),
        name=f"Preview · {row.get('name')} v{latest.get('version')}",
        idempotencyKey=payload.idempotencyKey,
        slots=[SlotSpec(templateKey=payload.templateKey, outputs=1)],
        defaultQuality=payload.quality,  # type: ignore[arg-type]
        modelId=payload.modelId,
        qcEnabled=False,
    )
    return create_run(ctx, launch, request=request, preset_override=snapshot, purpose="preset_preview")


# ---------------------------------------------------------------------------
# Mood board: reference images -> suggested recipe
# ---------------------------------------------------------------------------

MAX_REFERENCES = 6
_REFERENCE_SIDE = 1600


def _shrink_reference(data: bytes) -> tuple[bytes, int, int]:
    """Validate (strips metadata) and store at most 1600 px as JPEG."""

    clean, _mime, _w, _h = validate_image(data)
    with Image.open(io.BytesIO(clean)) as img:
        img.load()
        copy = img.convert("RGB")
    copy.thumbnail((_REFERENCE_SIDE, _REFERENCE_SIDE), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    copy.save(out, format="JPEG", quality=90)
    return out.getvalue(), copy.width, copy.height


@router.post("/orgs/{org_id}/presets/{preset_id}/references", response_model=PresetDetail)
async def add_references(
    preset_id: str,
    request: Request,
    files: list[UploadFile] = File(...),
    ctx: OrgContext = Depends(get_org_context),
) -> PresetDetail:
    authorize(ctx, "presets.manage")
    row = await asyncio.to_thread(_load_preset, ctx, preset_id)
    current = _references(row)
    if len(current) + len(files) > MAX_REFERENCES:
        raise bad_request(f"A mood board holds up to {MAX_REFERENCES} images.")
    added: list[dict] = []
    for upload in files:
        data = await upload.read(26 * 1024 * 1024)
        try:
            image, width, height = await asyncio.to_thread(_shrink_reference, data)
        except InvalidImage as exc:
            raise bad_request(f"{upload.filename or 'Image'}: {exc}") from exc
        ref_id = new_id()
        key = storage.org_key(ctx.org_id, "references", str(row["id"]), f"{ref_id}.jpg")
        await asyncio.to_thread(storage.store().put, key, image, "image/jpeg")
        added.append({"id": ref_id, "key": key, "width": width, "height": height, "createdAt": now_iso()})
    refs = current + added
    await asyncio.to_thread(
        lambda: db().table("brand_presets").update({"references_json": refs, "updated_at": now_iso()}).eq("id", row["id"]).eq("org_id", ctx.org_id).execute()
    )
    audit(ctx, "preset.references_added", "brand_preset", str(row["id"]), change={"count": len(added)}, request=request)
    return await asyncio.to_thread(_detail, {**row, "references_json": refs})


@router.delete("/orgs/{org_id}/presets/{preset_id}/references/{reference_id}", response_model=PresetDetail)
def remove_reference(preset_id: str, reference_id: str, request: Request, ctx: OrgContext = Depends(get_org_context)) -> PresetDetail:
    authorize(ctx, "presets.manage")
    row = _load_preset(ctx, preset_id)
    current = _references(row)
    target = next((r for r in current if str(r["id"]) == reference_id), None)
    if target is None:
        raise not_found("Image not found")
    refs = [r for r in current if r is not target]
    db().table("brand_presets").update({"references_json": refs, "updated_at": now_iso()}).eq("id", row["id"]).eq("org_id", ctx.org_id).execute()
    if storage.key_belongs_to_org(target["key"], ctx.org_id):
        try:
            storage.store().delete(target["key"])
        except Exception:  # noqa: BLE001 - orphaned object is harmless
            logger.warning("Could not delete reference %s", target["key"])
    audit(ctx, "preset.reference_removed", "brand_preset", str(row["id"]), request=request)
    return _detail({**row, "references_json": refs})


def _extract_url() -> str | None:
    explicit = os.getenv("GENERATION_PRESET_EXTRACT_URL", "").strip()
    if explicit:
        return explicit
    base = os.getenv("GENERATION_SERVER_URL", "").strip()
    return f"{base.rstrip('/')}/presets/extract" if base else None


async def _call_extractor(payload: dict[str, Any]) -> dict[str, Any] | None:
    url = _extract_url()
    if not url:
        return None
    headers: dict[str, str] = {}
    secret = os.getenv("GENERATION_SHARED_SECRET", "").strip()
    if secret:
        headers["X-Generation-Secret"] = secret
    async with httpx.AsyncClient(timeout=float(os.getenv("BUSINESS_EXTRACT_TIMEOUT", "90"))) as client:
        response = await client.post(url, json=payload, headers=headers)
    if response.status_code >= 400:
        logger.warning("Preset extractor returned %s", response.status_code)
        return None
    data = response.json()
    return data if isinstance(data, dict) else None


@router.post("/orgs/{org_id}/presets/{preset_id}/extract", response_model=ExtractResponse)
async def extract_recipe(preset_id: str, request: Request, ctx: OrgContext = Depends(get_org_context)) -> ExtractResponse:
    """Suggest a recipe from the mood board. Free; nothing is saved."""

    authorize(ctx, "presets.manage")
    row = await asyncio.to_thread(_load_preset, ctx, preset_id)
    refs = [r for r in _references(row) if storage.key_belongs_to_org(r["key"], ctx.org_id)]
    if not refs:
        raise conflict("Add a few mood-board images first.", "no_references")

    def load() -> list[dict[str, str]]:
        return [
            {"base64": base64.b64encode(storage.store().get(r["key"])).decode("ascii"), "mimeType": "image/jpeg"}
            for r in refs
        ]

    try:
        images = await asyncio.to_thread(load)
        result = await _call_extractor({"images": images})
    except Exception:  # noqa: BLE001 - best effort
        logger.warning("Preset extraction failed for %s", preset_id, exc_info=True)
        result = None
    if not result or not result.get("available") or not isinstance(result.get("recipe"), dict):
        return ExtractResponse(available=False, summary=str((result or {}).get("summary") or "We couldn't read the mood board. Try again."))
    try:
        recipe = Recipe(**_trim_recipe(result["recipe"]))
    except Exception:  # noqa: BLE001 - never trust model output shape
        logger.warning("Extractor returned an invalid recipe", exc_info=True)
        return ExtractResponse(available=False, summary="We couldn't read the mood board. Try again.")
    audit(ctx, "preset.recipe_suggested", "brand_preset", str(row["id"]), change={"images": len(refs)}, request=request)
    return ExtractResponse(available=True, recipe=recipe, summary=str(result.get("summary") or "")[:500])


def _trim_recipe(raw: dict[str, Any]) -> dict[str, Any]:
    """Clamp model output to the recipe limits before validation."""

    def text(value: Any, limit: int = _TEXT) -> str | None:
        cleaned = _clean(value if isinstance(value, str) else None)
        return cleaned[:limit] or None

    out: dict[str, Any] = {}
    for key in ("palette", "background", "surfaces", "framing", "depthOfField", "lens", "composition", "postProcessing", "mood"):
        out[key] = text(raw.get(key))
    out["notes"] = text(raw.get("notes"), 1200)
    lighting = raw.get("lighting") if isinstance(raw.get("lighting"), dict) else {}
    out["lighting"] = {k: text(lighting.get(k)) for k in ("direction", "softness", "temperature")}
    model = raw.get("model") if isinstance(raw.get("model"), dict) else {}
    out["model"] = {k: text(model.get(k)) for k in ("persona", "wardrobe", "styling")}
    colors = raw.get("paletteColors") if isinstance(raw.get("paletteColors"), list) else []
    out["paletteColors"] = [c.upper() for c in colors if isinstance(c, str) and re.match(_HEX, c)][:8]
    exclusions = raw.get("exclusions") if isinstance(raw.get("exclusions"), list) else []
    out["exclusions"] = [e for e in (text(x, 80) for x in exclusions) if e][:30]
    return out


# ---------------------------------------------------------------------------
# Preview history
# ---------------------------------------------------------------------------


@router.get("/orgs/{org_id}/presets/{preset_id}/previews", response_model=PresetPreviewList)
def list_previews(preset_id: str, ctx: OrgContext = Depends(get_org_context)) -> PresetPreviewList:
    """Recent "try on products" runs of this preset, newest first."""

    authorize(ctx, "presets.read")
    row = _load_preset(ctx, preset_id)
    versions = {str(v["id"]): v for v in _versions(str(row["id"]))}
    if not versions:
        return PresetPreviewList(previews=[])
    runs = (
        db()
        .table("batch_runs")
        .select("*")
        .eq("org_id", ctx.org_id)
        .in_("preset_version_id", list(versions))
        .order("created_at", desc=True)
        .limit(30)
        .execute()
        .data
        or []
    )
    runs = [r for r in runs if (r.get("config_snapshot") or {}).get("purpose") == "preset_preview"][:12]
    run_ids = [str(r["id"]) for r in runs]
    slots = db().table("batch_slots").select("*").in_("run_id", run_ids).order("position").execute().data or [] if run_ids else []
    asset_ids = [str(s["current_asset_id"]) for s in slots if s.get("current_asset_id")]
    assets = {
        str(a["id"]): a
        for a in (db().table("generated_assets").select("id,storage_key").in_("id", asset_ids).execute().data or [] if asset_ids else [])
    }
    by_run: dict[str, list[PreviewImage]] = {}
    for slot in slots:
        asset = assets.get(str(slot.get("current_asset_id")))
        by_run.setdefault(str(slot["run_id"]), []).append(
            PreviewImage(
                slotId=str(slot["id"]),
                productTitle=(slot.get("resolved_config") or {}).get("title") or "",
                state=str(slot["state"]),
                url=storage.read_url(asset["storage_key"]) if asset else None,
            )
        )
    out = []
    for run in runs:
        version = versions.get(str(run.get("preset_version_id")))
        images = by_run.get(str(run["id"]), [])
        first_slot = next((s for s in slots if str(s["run_id"]) == str(run["id"])), None)
        out.append(
            PresetPreviewRun(
                runId=str(run["id"]),
                version=int(version["version"]) if version else None,
                draft=bool(version and version.get("state") == "draft"),
                state=str(run["state"]),
                templateName=((first_slot or {}).get("resolved_config") or {}).get("templateName"),
                createdAt=run.get("created_at"),
                images=images,
            )
        )
    return PresetPreviewList(previews=out)
