"""Catalog: products, variants, source images, imports and worksets.

Identity rules (spec §2): products/variants are matched by external id, SKU or
an explicit manifest; file names only point a manifest row at an uploaded file.
Visually similar jewelry is never merged; only byte-identical files are
deduplicated (same sha256 within the org).
"""

from __future__ import annotations

import csv
import hashlib
import io
import logging
import mimetypes
import posixpath
import re
import zipfile
from typing import Any, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request, status
from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel, Field

from . import storage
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

CATEGORIES = ("ring", "earrings", "necklace", "bracelet", "pendant", "anklet", "brooch", "set", "other")
_CATEGORY_ALIASES = {
    "rings": "ring",
    "earring": "earrings",
    "studs": "earrings",
    "hoops": "earrings",
    "necklaces": "necklace",
    "chain": "necklace",
    "bracelets": "bracelet",
    "bangle": "bracelet",
    "pendants": "pendant",
    "charm": "pendant",
    "anklets": "anklet",
    "brooches": "brooch",
    "sets": "set",
}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
ALLOWED_FORMATS = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}
MAX_IMAGE_BYTES = 25 * 1024 * 1024
MAX_IMAGE_SIDE = 10_000
MAX_FILES_PER_IMPORT = 2000
MAX_ZIP_BYTES = 1024 * 1024 * 1024
MAX_ZIP_UNCOMPRESSED = 3 * 1024 * 1024 * 1024
MAX_ZIP_RATIO = 100
MAX_CSV_CHARS = 5 * 1024 * 1024
MAX_CSV_ROWS = 20_000
UPLOAD_URL_TTL = 30 * 60
CSV_COLUMNS = (
    "external_id",
    "sku",
    "product_title",
    "category",
    "variant_key",
    "source_filename_or_url",
    "source_role",
    "metal",
    "stone",
    "dimensions_mm",
)

Image.MAX_IMAGE_PIXELS = 80_000_000  # decompression-bomb guard


def normalize_category(value: str | None) -> tuple[str, bool]:
    """Returns (category, recognized)."""

    raw = (value or "").strip().lower()
    if raw in CATEGORIES:
        return raw, True
    if raw in _CATEGORY_ALIASES:
        return _CATEGORY_ALIASES[raw], True
    return "other", False


def guess_category(name: str) -> str | None:
    lowered = name.lower()
    for token, category in (
        ("earring", "earrings"),
        ("ring", "ring"),
        ("necklace", "necklace"),
        ("pendant", "pendant"),
        ("bracelet", "bracelet"),
        ("bangle", "bracelet"),
        ("anklet", "anklet"),
        ("brooch", "brooch"),
    ):
        if re.search(rf"(^|[^a-z]){token}", lowered):
            return category
    return None


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class ImageRef(BaseModel):
    id: str
    url: str | None = None
    role: str
    variantId: str | None = None
    width: int | None = None
    height: int | None = None


class Variant(BaseModel):
    id: str
    variantKey: str
    sku: str | None = None
    options: dict[str, Any] = Field(default_factory=dict)
    attributes: dict[str, Any] = Field(default_factory=dict)
    status: str


class ProductSummary(BaseModel):
    id: str
    brandId: str
    title: str
    category: str
    externalId: str | None = None
    status: str
    variantCount: int
    imageCount: int
    thumbnailUrl: str | None = None
    updatedAt: str | None = None


class ProductListResponse(BaseModel):
    products: list[ProductSummary]
    total: int
    nextOffset: int | None = None


class ProductDetail(ProductSummary):
    variants: list[Variant]
    images: list[ImageRef]
    metadata: dict[str, Any] = Field(default_factory=dict)


class UpdateProductPayload(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=300)
    category: str | None = None
    archived: bool | None = None


class UpdateVariantPayload(BaseModel):
    sku: str | None = Field(default=None, max_length=120)
    attributes: dict[str, Any] | None = None


class ImportFileSpec(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    contentType: str = Field(min_length=3, max_length=100)
    size: int = Field(ge=1)


class CreateImportPayload(BaseModel):
    brandId: str | None = None
    kind: Literal["csv", "images", "zip"]
    csv: str | None = Field(default=None, max_length=MAX_CSV_CHARS)
    defaultCategory: str | None = None
    files: list[ImportFileSpec] = Field(default_factory=list, max_length=MAX_FILES_PER_IMPORT)


class UploadTarget(BaseModel):
    name: str
    uploadUrl: str
    headers: dict[str, str]
    expiresAt: str


class ImportIssue(BaseModel):
    code: str
    message: str
    row: int | None = None
    file: str | None = None
    sku: str | None = None


class ImportReport(BaseModel):
    productsCreated: int = 0
    productsUpdated: int = 0
    variantsCreated: int = 0
    imagesImported: int = 0
    imagesReused: int = 0
    errors: list[ImportIssue] = Field(default_factory=list)
    warnings: list[ImportIssue] = Field(default_factory=list)


class ImportResponse(BaseModel):
    id: str
    brandId: str
    kind: str
    state: str
    fileCount: int
    report: ImportReport
    createdAt: str | None = None
    uploads: list[UploadTarget] = Field(default_factory=list)


class ImportListResponse(BaseModel):
    imports: list[ImportResponse]


class WorksetItemRef(BaseModel):
    productId: str
    variantId: str | None = None


class CreateWorksetPayload(BaseModel):
    brandId: str | None = None
    name: str = Field(min_length=1, max_length=200)
    items: list[WorksetItemRef] = Field(default_factory=list, max_length=5000)


class UpdateWorksetPayload(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    archived: bool | None = None


class WorksetItemsPayload(BaseModel):
    add: list[WorksetItemRef] = Field(default_factory=list, max_length=5000)
    remove: list[str] = Field(default_factory=list, max_length=5000)


class WorksetItem(BaseModel):
    id: str
    productId: str
    variantId: str | None = None
    title: str
    category: str
    sku: str | None = None
    variantKey: str | None = None
    thumbnailUrl: str | None = None
    imageCount: int = 0


class Workset(BaseModel):
    id: str
    brandId: str
    name: str
    archived: bool
    itemCount: int
    createdAt: str | None = None
    updatedAt: str | None = None


class WorksetDetail(Workset):
    items: list[WorksetItem]


class WorksetListResponse(BaseModel):
    worksets: list[Workset]


# ---------------------------------------------------------------------------
# Image validation
# ---------------------------------------------------------------------------


class InvalidImage(Exception):
    pass


def validate_image(data: bytes) -> tuple[bytes, str, int, int]:
    """Decode-validate an image; strip metadata. Returns (bytes, mime, w, h)."""

    if not data:
        raise InvalidImage("The file is empty.")
    if len(data) > MAX_IMAGE_BYTES:
        raise InvalidImage("The image is larger than 25 MB.")
    try:
        with Image.open(io.BytesIO(data)) as probe:
            probe.verify()
        with Image.open(io.BytesIO(data)) as img:
            fmt = (img.format or "").upper()
            if fmt not in ALLOWED_FORMATS:
                raise InvalidImage("Only JPEG, PNG and WebP images are supported.")
            width, height = img.size
            if width < 64 or height < 64:
                raise InvalidImage("The image is too small (minimum 64 px).")
            if max(width, height) > MAX_IMAGE_SIDE:
                raise InvalidImage("The image is too large (maximum 10,000 px per side).")
            has_metadata = bool(img.info.get("exif")) or bool(img.getexif())
            if not has_metadata:
                return data, ALLOWED_FORMATS[fmt], width, height
            # Re-encode without EXIF (location, device) at near-lossless quality.
            out = io.BytesIO()
            img.load()
            clean = img.copy()
            if fmt == "JPEG":
                clean.save(out, format="JPEG", quality=95, subsampling=0)
            elif fmt == "WEBP":
                clean.save(out, format="WEBP", quality=95)
            else:
                clean.save(out, format="PNG")
            return out.getvalue(), ALLOWED_FORMATS[fmt], width, height
    except InvalidImage:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError, SyntaxError) as exc:
        raise InvalidImage("The file isn't a readable image.") from exc


def store_source_image(org_id: str, data: bytes, original_name: str) -> tuple[dict[str, Any], bool]:
    """Validate and store an image as an org source asset (dedup by sha256).

    Returns (source_asset_row, reused)."""

    clean, mime, width, height = validate_image(data)
    digest = hashlib.sha256(clean).hexdigest()
    existing = first(
        db().table("source_assets").select("*").eq("org_id", org_id).eq("sha256", digest).limit(1).execute().data
    )
    if existing:
        return existing, True
    asset_id = new_id()
    ext = mimetypes.guess_extension(mime) or ".img"
    key = storage.org_key(org_id, "sources", f"{asset_id}{ext}")
    storage.store().put(key, clean, mime)
    row = {
        "id": asset_id,
        "org_id": org_id,
        "storage_key": key,
        "sha256": digest,
        "mime": mime,
        "width": width,
        "height": height,
        "original_filename": original_name[:255],
        "origin": "upload",
        "created_at": now_iso(),
    }
    try:
        db().table("source_assets").insert(row).execute()
    except Exception:
        # Lost a race with an identical upload: reuse the winner.
        existing = first(
            db().table("source_assets").select("*").eq("org_id", org_id).eq("sha256", digest).limit(1).execute().data
        )
        if existing:
            storage.store().delete(key)
            return existing, True
        raise
    return row, False


# ---------------------------------------------------------------------------
# Archive extraction
# ---------------------------------------------------------------------------


class InvalidArchive(Exception):
    pass


def _safe_member_name(name: str) -> str | None:
    if not name or name.endswith("/"):
        return None
    normalized = posixpath.normpath(name.replace("\\", "/"))
    if normalized.startswith(("/", "../")) or normalized == ".." or ":" in normalized.split("/")[0]:
        raise InvalidArchive("The archive contains unsafe paths.")
    parts = normalized.split("/")
    if any(p.startswith(".") for p in parts) or parts[0] == "__MACOSX":
        return None
    return normalized


def extract_zip(data: bytes) -> tuple[list[tuple[str, bytes]], str | None, list[ImportIssue]]:
    """Return (image files, csv text, warnings) with zip-slip/bomb guards."""

    warnings: list[ImportIssue] = []
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise InvalidArchive("The file isn't a valid ZIP archive.") from exc
    with archive:
        members = archive.infolist()
        if len(members) > MAX_FILES_PER_IMPORT + 50:
            raise InvalidArchive(f"The archive has more than {MAX_FILES_PER_IMPORT} files.")
        total = 0
        images: list[tuple[str, bytes]] = []
        csv_text: str | None = None
        for info in members:
            name = _safe_member_name(info.filename)
            if name is None:
                continue
            if info.flag_bits & 0x1:
                raise InvalidArchive("Encrypted archives aren't supported.")
            total += info.file_size
            if total > MAX_ZIP_UNCOMPRESSED:
                raise InvalidArchive("The archive expands to more than 3 GB.")
            if info.compress_size and info.file_size / max(1, info.compress_size) > MAX_ZIP_RATIO:
                raise InvalidArchive("The archive looks like a compression bomb.")
            ext = posixpath.splitext(name)[1].lower()
            if ext == ".csv":
                if csv_text is not None:
                    warnings.append(ImportIssue(code="extra_csv", message="Only the first CSV file is used.", file=name))
                    continue
                if info.file_size > MAX_CSV_CHARS:
                    raise InvalidArchive("The CSV file is larger than 5 MB.")
                csv_text = archive.read(info).decode("utf-8-sig", errors="replace")
                continue
            if ext not in IMAGE_EXTENSIONS:
                warnings.append(ImportIssue(code="skipped_file", message="Not an image or CSV; skipped.", file=name))
                continue
            if info.file_size > MAX_IMAGE_BYTES:
                warnings.append(ImportIssue(code="invalid_file", message="The image is larger than 25 MB.", file=name))
                continue
            images.append((name, archive.read(info)))
    return images, csv_text, warnings


# ---------------------------------------------------------------------------
# CSV manifest
# ---------------------------------------------------------------------------


def parse_manifest(text: str) -> tuple[list[dict[str, str]], list[ImportIssue]]:
    errors: list[ImportIssue] = []
    reader = csv.DictReader(io.StringIO(text.lstrip("﻿")))
    headers = [h.strip().lower() for h in (reader.fieldnames or [])]
    if not headers:
        return [], [ImportIssue(code="empty_csv", message="The CSV file has no header row.")]
    unknown = [h for h in headers if h and h not in CSV_COLUMNS]
    if not ({"sku", "product_title", "external_id"} & set(headers)):
        errors.append(
            ImportIssue(code="missing_columns", message="The CSV needs at least one of: sku, product_title, external_id.")
        )
        return [], errors
    if "source_filename_or_url" not in headers:
        errors.append(ImportIssue(code="missing_columns", message="The CSV needs a source_filename_or_url column."))
        return [], errors
    rows: list[dict[str, str]] = []
    for index, raw in enumerate(reader, start=2):
        if index - 1 > MAX_CSV_ROWS:
            errors.append(ImportIssue(code="too_many_rows", message=f"Only the first {MAX_CSV_ROWS} rows were read."))
            break
        row = {(k or "").strip().lower(): (v or "").strip() for k, v in raw.items() if k}
        if not any(row.values()):
            continue
        row["_row"] = str(index)
        rows.append(row)
    if unknown:
        errors.append(
            ImportIssue(code="unknown_columns", message=f"Ignored unknown columns: {', '.join(sorted(unknown))}.")
        )
    return rows, errors


# ---------------------------------------------------------------------------
# Catalog upserts
# ---------------------------------------------------------------------------


def _find_product(org_id: str, brand_id: str, external_id: str | None, title: str) -> dict | None:
    query = db().table("products").select("*").eq("org_id", org_id).eq("brand_id", brand_id)
    if external_id:
        return first(query.eq("external_id", external_id).limit(1).execute().data)
    return first(query.eq("title", title).is_("external_id", "null").limit(1).execute().data)


def _upsert_product(
    org_id: str, brand_id: str, *, external_id: str | None, title: str, category: str, metadata: dict, report: ImportReport
) -> dict:
    existing = _find_product(org_id, brand_id, external_id, title)
    if existing:
        changes = {"title": title, "category": category, "status": "active", "updated_at": now_iso()}
        if metadata:
            changes["metadata_json"] = {**(existing.get("metadata_json") or {}), **metadata}
        db().table("products").update(changes).eq("id", existing["id"]).eq("org_id", org_id).execute()
        report.productsUpdated += 1
        return {**existing, **changes}
    row = {
        "id": new_id(),
        "org_id": org_id,
        "brand_id": brand_id,
        "title": title[:300],
        "category": category,
        "external_id": external_id,
        "status": "active",
        "metadata_json": metadata,
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }
    db().table("products").insert(row).execute()
    report.productsCreated += 1
    return row


def _upsert_variant(org_id: str, product_id: str, variant_key: str, sku: str | None, attrs: dict, report: ImportReport) -> dict:
    existing = first(
        db().table("variants").select("*").eq("product_id", product_id).eq("variant_key", variant_key).limit(1).execute().data
    )
    if existing:
        changes: dict[str, Any] = {"updated_at": now_iso(), "status": "active"}
        if sku:
            changes["sku"] = sku
        if attrs:
            changes["physical_attributes_json"] = {**(existing.get("physical_attributes_json") or {}), **attrs}
        db().table("variants").update(changes).eq("id", existing["id"]).execute()
        return {**existing, **changes}
    row = {
        "id": new_id(),
        "org_id": org_id,
        "product_id": product_id,
        "variant_key": variant_key[:200],
        "sku": sku,
        "options_json": {},
        "physical_attributes_json": attrs,
        "status": "active",
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }
    db().table("variants").insert(row).execute()
    report.variantsCreated += 1
    return row


def _link(org_id: str, product_id: str, variant_id: str | None, asset_id: str, role: str, order: int) -> None:
    query = (
        db()
        .table("source_asset_links")
        .select("id")
        .eq("product_id", product_id)
        .eq("source_asset_id", asset_id)
    )
    query = query.eq("variant_id", variant_id) if variant_id else query.is_("variant_id", "null")
    if first(query.limit(1).execute().data):
        return
    db().table("source_asset_links").insert(
        {
            "id": new_id(),
            "org_id": org_id,
            "product_id": product_id,
            "variant_id": variant_id,
            "source_asset_id": asset_id,
            "role": (role or "primary")[:40],
            "sort_order": order,
            "created_at": now_iso(),
        }
    ).execute()


def apply_import(
    org_id: str,
    brand_id: str,
    *,
    files: list[tuple[str, bytes]],
    csv_text: str | None,
    default_category: str | None,
    report: ImportReport,
) -> None:
    """Validate/store files and build catalog records. Mutates ``report``."""

    stored: dict[str, dict] = {}
    for name, data in files:
        base = posixpath.basename(name).lower()
        if base in stored:
            report.errors.append(
                ImportIssue(code="duplicate_filename", message="Two files share this name; the second was skipped.", file=name)
            )
            continue
        try:
            asset, reused = store_source_image(org_id, data, posixpath.basename(name))
        except InvalidImage as exc:
            report.errors.append(ImportIssue(code="invalid_file", message=str(exc), file=name))
            continue
        stored[base] = asset
        if reused:
            report.imagesReused += 1
        else:
            report.imagesImported += 1

    if csv_text is None:
        _apply_image_only(org_id, brand_id, stored, default_category, report)
        return

    rows, issues = parse_manifest(csv_text)
    for issue in issues:
        (report.errors if issue.code in {"missing_columns", "empty_csv"} else report.warnings).append(issue)
    used_files: set[str] = set()
    sku_owner: dict[str, str] = {}
    products: dict[str, dict] = {}
    for order, row in enumerate(rows):
        line = int(row["_row"])
        sku = row.get("sku") or None
        external_id = row.get("external_id") or None
        title = row.get("product_title") or ""
        if not title and not external_id and not sku:
            report.errors.append(ImportIssue(code="missing_identity", message="Row has no product_title, external_id or sku.", row=line))
            continue
        title = title or (external_id or sku or "")
        product_key = f"ext:{external_id}" if external_id else f"title:{title.lower()}"
        if sku:
            owner = sku_owner.setdefault(sku.lower(), product_key)
            if owner != product_key:
                report.errors.append(
                    ImportIssue(code="duplicate_sku", message="This SKU already belongs to another product in the file.", row=line, sku=sku)
                )
                continue
        category, recognized = normalize_category(row.get("category"))
        if not recognized:
            report.warnings.append(
                ImportIssue(
                    code="unknown_category",
                    message=f"Unknown category '{row.get('category') or ''}', set to 'other'. Check framing before running.",
                    row=line,
                    sku=sku,
                )
            )
        source = row.get("source_filename_or_url") or ""
        if source.lower().startswith(("http://", "https://")):
            report.errors.append(
                ImportIssue(
                    code="remote_url",
                    message="Image URLs aren't supported yet. Include the image file in the upload.",
                    row=line,
                    sku=sku,
                )
            )
            continue
        asset = stored.get(posixpath.basename(source).lower()) if source else None
        if source and asset is None:
            report.errors.append(ImportIssue(code="missing_image", message=f"No uploaded file named {source}.", row=line, sku=sku))
            continue
        attrs = {k: row[k] for k in ("metal", "stone", "dimensions_mm") if row.get(k)}
        product = products.get(product_key)
        if product is None:
            product = _upsert_product(
                org_id, brand_id, external_id=external_id, title=title, category=category, metadata={}, report=report
            )
            products[product_key] = product
        variant_id = None
        variant_key = row.get("variant_key") or sku
        if variant_key:
            variant_id = _upsert_variant(org_id, product["id"], variant_key, sku, attrs, report)["id"]
        elif attrs:
            db().table("products").update(
                {"metadata_json": {**(product.get("metadata_json") or {}), **attrs}, "updated_at": now_iso()}
            ).eq("id", product["id"]).execute()
        if asset is not None:
            _link(org_id, product["id"], variant_id, asset["id"], row.get("source_role") or "primary", order)
            used_files.add(posixpath.basename(source).lower())
    for base in stored:
        if base not in used_files:
            report.warnings.append(
                ImportIssue(code="unreferenced_file", message="Uploaded but not referenced by any CSV row.", file=base)
            )


def _apply_image_only(
    org_id: str, brand_id: str, stored: dict[str, dict], default_category: str | None, report: ImportReport
) -> None:
    default, _ = normalize_category(default_category) if default_category else (None, False)
    for order, (base, asset) in enumerate(sorted(stored.items())):
        title = posixpath.splitext(base)[0].replace("_", " ").replace("-", " ").strip() or base
        category = default or guess_category(base)
        if category is None:
            category = "other"
            report.warnings.append(
                ImportIssue(
                    code="unknown_category",
                    message="Couldn't tell the jewelry type; set to 'other'. Edit the product before running.",
                    file=base,
                )
            )
        product = _upsert_product(org_id, brand_id, external_id=None, title=title, category=category, metadata={}, report=report)
        _link(org_id, product["id"], None, asset["id"], "primary", order)


# ---------------------------------------------------------------------------
# Import lifecycle
# ---------------------------------------------------------------------------


def _import_response(row: dict, uploads: list[UploadTarget] | None = None) -> ImportResponse:
    report = row.get("report_json") or {}
    return ImportResponse(
        id=str(row["id"]),
        brandId=str(row["brand_id"]),
        kind=str(row["kind"]),
        state=str(row["state"]),
        fileCount=len(row.get("files_json") or []),
        report=ImportReport(**report) if report else ImportReport(),
        createdAt=row.get("created_at"),
        uploads=uploads or [],
    )


def _load_import(ctx: OrgContext, import_id: str) -> dict:
    if not is_uuid(import_id):
        raise not_found("Import not found")
    row = first(db().table("imports").select("*").eq("id", import_id).eq("org_id", ctx.org_id).limit(1).execute().data)
    if row is None:
        raise not_found("Import not found")
    return row


def process_import(import_id: str, org_id: str) -> None:
    """Background task: read uploaded files and build the catalog."""

    row = first(db().table("imports").select("*").eq("id", import_id).eq("org_id", org_id).limit(1).execute().data)
    if row is None:
        return
    report = ImportReport()
    try:
        files: list[tuple[str, bytes]] = []
        csv_text = row.get("csv_text")
        for spec in row.get("files_json") or []:
            key = spec["key"]
            if not storage.key_belongs_to_org(key, org_id):
                raise RuntimeError("upload key outside org")
            if not storage.store().exists(key):
                report.errors.append(ImportIssue(code="upload_missing", message="This file was never uploaded.", file=spec["name"]))
                continue
            data = storage.store().get(key)
            if row["kind"] == "zip":
                images, zip_csv, warnings = extract_zip(data)
                files.extend(images)
                report.warnings.extend(warnings)
                csv_text = csv_text or zip_csv
            else:
                files.append((spec["name"], data))
        apply_import(
            org_id,
            str(row["brand_id"]),
            files=files,
            csv_text=csv_text,
            default_category=row.get("default_category"),
            report=report,
        )
        state = "completed"
    except InvalidArchive as exc:
        report.errors.append(ImportIssue(code="invalid_archive", message=str(exc)))
        state = "failed"
    except Exception:
        logger.exception("Import %s failed", import_id)
        report.errors.append(ImportIssue(code="internal_error", message="The import failed. Try again."))
        state = "failed"
    finally:
        # Raw uploads are only needed for processing.
        for spec in row.get("files_json") or []:
            try:
                storage.store().delete(spec["key"])
            except Exception:
                pass
    db().table("imports").update(
        {"state": state, "report_json": report.model_dump(), "csv_text": None, "updated_at": now_iso()}
    ).eq("id", import_id).execute()


@router.post("/orgs/{org_id}/imports", response_model=ImportResponse, status_code=status.HTTP_201_CREATED)
def create_import(payload: CreateImportPayload, request: Request, ctx: OrgContext = Depends(get_org_context)) -> ImportResponse:
    authorize(ctx, "catalog.import")
    brand = load_brand(ctx, payload.brandId)
    if payload.kind == "csv" and not payload.csv:
        raise bad_request("Add the CSV content.")
    if payload.kind == "zip" and len(payload.files) != 1:
        raise bad_request("Upload exactly one ZIP file.")
    if payload.kind == "images" and not payload.files:
        raise bad_request("Add at least one image.")
    import_id = new_id()
    specs: list[dict] = []
    uploads: list[UploadTarget] = []
    for index, spec in enumerate(payload.files):
        ext = posixpath.splitext(spec.name)[1].lower()
        if payload.kind == "zip":
            if ext != ".zip" or spec.size > MAX_ZIP_BYTES:
                raise bad_request("Upload a .zip file up to 1 GB.")
            content_type = "application/zip"
        else:
            if ext not in IMAGE_EXTENSIONS or spec.size > MAX_IMAGE_BYTES:
                raise bad_request(f"{spec.name}: only JPEG, PNG or WebP images up to 25 MB.")
            content_type = mimetypes.types_map.get(ext, "application/octet-stream")
        key = storage.org_key(ctx.org_id, "uploads", import_id, f"{index:05d}{ext}")
        specs.append({"name": posixpath.basename(spec.name.replace("\\", "/"))[:255], "key": key, "size": spec.size})
        uploads.append(
            UploadTarget(
                name=spec.name,
                uploadUrl=storage.store().signed_upload_url(key, content_type, UPLOAD_URL_TTL),
                headers={"Content-Type": content_type},
                expiresAt=storage.expires_at(UPLOAD_URL_TTL),
            )
        )
    row = {
        "id": import_id,
        "org_id": ctx.org_id,
        "brand_id": brand["id"],
        "kind": payload.kind,
        "state": "awaiting_upload",
        "csv_text": payload.csv,
        "default_category": payload.defaultCategory,
        "files_json": specs,
        "report_json": {},
        "created_by": ctx.user.id,
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }
    db().table("imports").insert(row).execute()
    audit(ctx, "catalog.import_started", "import", import_id, brand_id=str(brand["id"]), change={"kind": payload.kind, "files": len(specs)}, request=request)
    return _import_response(row, uploads)


@router.post(
    "/orgs/{org_id}/imports/{import_id}/finalize", response_model=ImportResponse, status_code=status.HTTP_202_ACCEPTED
)
def finalize_import(
    import_id: str, background: BackgroundTasks, ctx: OrgContext = Depends(get_org_context)
) -> ImportResponse:
    authorize(ctx, "catalog.import")
    row = _load_import(ctx, import_id)
    claimed = (
        db()
        .table("imports")
        .update({"state": "processing", "updated_at": now_iso()}, count="exact")
        .eq("id", import_id)
        .eq("org_id", ctx.org_id)
        .eq("state", "awaiting_upload")
        .execute()
    )
    if not (claimed.count or 0):
        raise conflict("This import was already finalized.", "import_finalized")
    background.add_task(process_import, import_id, ctx.org_id)
    return _import_response({**row, "state": "processing"})


@router.get("/orgs/{org_id}/imports", response_model=ImportListResponse)
def list_imports(ctx: OrgContext = Depends(get_org_context)) -> ImportListResponse:
    authorize(ctx, "catalog.read")
    rows = (
        db().table("imports").select("*").eq("org_id", ctx.org_id).order("created_at", desc=True).limit(50).execute().data or []
    )
    return ImportListResponse(imports=[_import_response(r) for r in rows])


@router.get("/orgs/{org_id}/imports/{import_id}", response_model=ImportResponse)
def get_import(import_id: str, ctx: OrgContext = Depends(get_org_context)) -> ImportResponse:
    authorize(ctx, "catalog.read")
    return _import_response(_load_import(ctx, import_id))


# ---------------------------------------------------------------------------
# Products
# ---------------------------------------------------------------------------


def links_for(product_ids: list[str]) -> list[dict]:
    if not product_ids:
        return []
    return (
        db().table("source_asset_links").select("*").in_("product_id", product_ids).order("sort_order").execute().data or []
    )


def assets_by_id(asset_ids: list[str]) -> dict[str, dict]:
    if not asset_ids:
        return {}
    rows = db().table("source_assets").select("*").in_("id", list(set(asset_ids))).execute().data or []
    return {str(r["id"]): r for r in rows}


def _summary(row: dict, variants: int, links: list[dict], assets: dict[str, dict]) -> ProductSummary:
    thumb = None
    if links:
        asset = assets.get(str(links[0]["source_asset_id"]))
        thumb = storage.read_url(asset["storage_key"]) if asset else None
    return ProductSummary(
        id=str(row["id"]),
        brandId=str(row["brand_id"]),
        title=row.get("title") or "",
        category=row.get("category") or "other",
        externalId=row.get("external_id"),
        status=row.get("status") or "active",
        variantCount=variants,
        imageCount=len(links),
        thumbnailUrl=thumb,
        updatedAt=row.get("updated_at"),
    )


def load_product(ctx: OrgContext, product_id: str) -> dict:
    if not is_uuid(product_id):
        raise not_found("Product not found")
    row = first(db().table("products").select("*").eq("id", product_id).eq("org_id", ctx.org_id).limit(1).execute().data)
    if row is None:
        raise not_found("Product not found")
    return row


@router.get("/orgs/{org_id}/products", response_model=ProductListResponse)
def list_products(
    ctx: OrgContext = Depends(get_org_context),
    brandId: str | None = None,
    q: str | None = Query(default=None, max_length=200),
    category: str | None = None,
    includeArchived: bool = False,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
) -> ProductListResponse:
    authorize(ctx, "catalog.read")
    query = db().table("products").select("*").eq("org_id", ctx.org_id)
    if brandId:
        query = query.eq("brand_id", load_brand(ctx, brandId)["id"])
    if category:
        query = query.eq("category", normalize_category(category)[0])
    if not includeArchived:
        query = query.eq("status", "active")
    rows = query.order("updated_at", desc=True).execute().data or []
    if q:
        needle = q.strip().lower()
        skus = {
            str(v["product_id"])
            for v in (db().table("variants").select("product_id,sku").eq("org_id", ctx.org_id).execute().data or [])
            if needle in str(v.get("sku") or "").lower()
        }
        rows = [
            r
            for r in rows
            if needle in str(r.get("title") or "").lower()
            or needle in str(r.get("external_id") or "").lower()
            or str(r["id"]) in skus
        ]
    total = len(rows)
    page = rows[offset : offset + limit]
    ids = [str(r["id"]) for r in page]
    variants = db().table("variants").select("id,product_id").in_("product_id", ids).execute().data or [] if ids else []
    counts: dict[str, int] = {}
    for v in variants:
        counts[str(v["product_id"])] = counts.get(str(v["product_id"]), 0) + 1
    links = links_for(ids)
    assets = assets_by_id([str(l["source_asset_id"]) for l in links])
    by_product: dict[str, list[dict]] = {}
    for link in links:
        by_product.setdefault(str(link["product_id"]), []).append(link)
    return ProductListResponse(
        products=[_summary(r, counts.get(str(r["id"]), 0), by_product.get(str(r["id"]), []), assets) for r in page],
        total=total,
        nextOffset=offset + limit if offset + limit < total else None,
    )


@router.get("/orgs/{org_id}/products/{product_id}", response_model=ProductDetail)
def get_product(product_id: str, ctx: OrgContext = Depends(get_org_context)) -> ProductDetail:
    authorize(ctx, "catalog.read")
    row = load_product(ctx, product_id)
    variants = db().table("variants").select("*").eq("product_id", row["id"]).order("variant_key").execute().data or []
    links = links_for([str(row["id"])])
    assets = assets_by_id([str(l["source_asset_id"]) for l in links])
    summary = _summary(row, len(variants), links, assets)
    images = []
    for link in links:
        asset = assets.get(str(link["source_asset_id"]))
        if asset is None:
            continue
        images.append(
            ImageRef(
                id=str(asset["id"]),
                url=storage.read_url(asset["storage_key"]),
                role=link.get("role") or "primary",
                variantId=str(link["variant_id"]) if link.get("variant_id") else None,
                width=asset.get("width"),
                height=asset.get("height"),
            )
        )
    return ProductDetail(
        **summary.model_dump(),
        variants=[
            Variant(
                id=str(v["id"]),
                variantKey=v.get("variant_key") or "",
                sku=v.get("sku"),
                options=v.get("options_json") or {},
                attributes=v.get("physical_attributes_json") or {},
                status=v.get("status") or "active",
            )
            for v in variants
        ],
        images=images,
        metadata=row.get("metadata_json") or {},
    )


@router.patch("/orgs/{org_id}/products/{product_id}", response_model=ProductDetail)
def update_product(
    product_id: str, payload: UpdateProductPayload, request: Request, ctx: OrgContext = Depends(get_org_context)
) -> ProductDetail:
    authorize(ctx, "catalog.update")
    row = load_product(ctx, product_id)
    changes: dict[str, Any] = {}
    if payload.title is not None:
        changes["title"] = payload.title.strip()
    if payload.category is not None:
        category, recognized = normalize_category(payload.category)
        if not recognized:
            raise bad_request(f"Category must be one of: {', '.join(CATEGORIES)}.")
        changes["category"] = category
    if payload.archived is not None:
        changes["status"] = "archived" if payload.archived else "active"
    if changes:
        changes["updated_at"] = now_iso()
        db().table("products").update(changes).eq("id", row["id"]).eq("org_id", ctx.org_id).execute()
        audit(ctx, "catalog.product_updated", "product", str(row["id"]), brand_id=str(row["brand_id"]), change=changes, request=request)
    return get_product(product_id, ctx)


@router.patch("/orgs/{org_id}/products/{product_id}/variants/{variant_id}", response_model=ProductDetail)
def update_variant(
    product_id: str,
    variant_id: str,
    payload: UpdateVariantPayload,
    request: Request,
    ctx: OrgContext = Depends(get_org_context),
) -> ProductDetail:
    authorize(ctx, "catalog.update")
    product = load_product(ctx, product_id)
    if not is_uuid(variant_id):
        raise not_found("Variant not found")
    variant = first(
        db().table("variants").select("*").eq("id", variant_id).eq("product_id", product["id"]).limit(1).execute().data
    )
    if variant is None:
        raise not_found("Variant not found")
    changes: dict[str, Any] = {"updated_at": now_iso()}
    if payload.sku is not None:
        changes["sku"] = payload.sku.strip() or None
    if payload.attributes is not None:
        changes["physical_attributes_json"] = {k: str(v)[:200] for k, v in payload.attributes.items()}
    db().table("variants").update(changes).eq("id", variant["id"]).execute()
    audit(ctx, "catalog.variant_updated", "variant", str(variant["id"]), change=changes, request=request)
    return get_product(product_id, ctx)


@router.get("/orgs/{org_id}/categories")
def list_categories(ctx: OrgContext = Depends(get_org_context)) -> dict[str, list[str]]:
    authorize(ctx, "catalog.read")
    return {"categories": list(CATEGORIES)}


# ---------------------------------------------------------------------------
# Worksets ("Collections" in the UI)
# ---------------------------------------------------------------------------


def load_workset(ctx: OrgContext, workset_id: str) -> dict:
    if not is_uuid(workset_id):
        raise not_found("Collection not found")
    row = first(db().table("worksets").select("*").eq("id", workset_id).eq("org_id", ctx.org_id).limit(1).execute().data)
    if row is None:
        raise not_found("Collection not found")
    return row


def _validate_refs(ctx: OrgContext, brand_id: str, refs: list[WorksetItemRef]) -> list[tuple[str, str | None]]:
    """Every referenced product/variant must be in this org and brand."""

    product_ids = list({r.productId for r in refs if is_uuid(r.productId)})
    if len(product_ids) != len({r.productId for r in refs}):
        raise bad_request("Unknown product in the selection.")
    products = (
        db().table("products").select("id,brand_id").eq("org_id", ctx.org_id).in_("id", product_ids).execute().data or []
        if product_ids
        else []
    )
    known = {str(p["id"]) for p in products if str(p["brand_id"]) == str(brand_id)}
    variant_ids = list({r.variantId for r in refs if r.variantId})
    variants = (
        db().table("variants").select("id,product_id").eq("org_id", ctx.org_id).in_("id", variant_ids).execute().data or []
        if variant_ids
        else []
    )
    variant_product = {str(v["id"]): str(v["product_id"]) for v in variants}
    out: list[tuple[str, str | None]] = []
    for ref in refs:
        if ref.productId not in known:
            raise bad_request("Some products aren't in this brand.")
        if ref.variantId is not None and variant_product.get(ref.variantId) != ref.productId:
            raise bad_request("Some variants don't belong to their product.")
        out.append((ref.productId, ref.variantId))
    return out


def _add_items(ctx: OrgContext, workset: dict, refs: list[tuple[str, str | None]]) -> int:
    existing = db().table("workset_items").select("product_id,variant_id").eq("workset_id", workset["id"]).execute().data or []
    seen = {(str(e["product_id"]), str(e["variant_id"]) if e.get("variant_id") else None) for e in existing}
    rows = []
    for product_id, variant_id in refs:
        if (product_id, variant_id) in seen:
            continue
        seen.add((product_id, variant_id))
        rows.append(
            {
                "id": new_id(),
                "org_id": ctx.org_id,
                "workset_id": workset["id"],
                "product_id": product_id,
                "variant_id": variant_id,
                "created_at": now_iso(),
            }
        )
    if rows:
        db().table("workset_items").insert(rows).execute()
    return len(rows)


def _workset(row: dict, count: int) -> Workset:
    return Workset(
        id=str(row["id"]),
        brandId=str(row["brand_id"]),
        name=row.get("name") or "",
        archived=bool(row.get("archived_at")),
        itemCount=count,
        createdAt=row.get("created_at"),
        updatedAt=row.get("updated_at"),
    )


@router.get("/orgs/{org_id}/worksets", response_model=WorksetListResponse)
def list_worksets(ctx: OrgContext = Depends(get_org_context), includeArchived: bool = False) -> WorksetListResponse:
    authorize(ctx, "collections.read")
    query = db().table("worksets").select("*").eq("org_id", ctx.org_id)
    if not includeArchived:
        query = query.is_("archived_at", "null")
    rows = query.order("updated_at", desc=True).execute().data or []
    ids = [str(r["id"]) for r in rows]
    items = db().table("workset_items").select("workset_id").in_("workset_id", ids).execute().data or [] if ids else []
    counts: dict[str, int] = {}
    for item in items:
        counts[str(item["workset_id"])] = counts.get(str(item["workset_id"]), 0) + 1
    return WorksetListResponse(worksets=[_workset(r, counts.get(str(r["id"]), 0)) for r in rows])


@router.post("/orgs/{org_id}/worksets", response_model=WorksetDetail, status_code=status.HTTP_201_CREATED)
def create_workset(payload: CreateWorksetPayload, request: Request, ctx: OrgContext = Depends(get_org_context)) -> WorksetDetail:
    authorize(ctx, "collections.manage")
    brand = load_brand(ctx, payload.brandId)
    refs = _validate_refs(ctx, str(brand["id"]), payload.items)
    row = {
        "id": new_id(),
        "org_id": ctx.org_id,
        "brand_id": brand["id"],
        "name": payload.name.strip(),
        "archived_at": None,
        "created_by": ctx.user.id,
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }
    db().table("worksets").insert(row).execute()
    _add_items(ctx, row, refs)
    audit(ctx, "collection.created", "workset", row["id"], brand_id=str(brand["id"]), change={"name": row["name"], "items": len(refs)}, request=request)
    return get_workset(row["id"], ctx)


def workset_item_rows(ctx: OrgContext, workset_id: str) -> list[dict]:
    return (
        db().table("workset_items").select("*").eq("workset_id", workset_id).eq("org_id", ctx.org_id).order("created_at").execute().data
        or []
    )


@router.get("/orgs/{org_id}/worksets/{workset_id}", response_model=WorksetDetail)
def get_workset(workset_id: str, ctx: OrgContext = Depends(get_org_context)) -> WorksetDetail:
    authorize(ctx, "collections.read")
    row = load_workset(ctx, workset_id)
    items = workset_item_rows(ctx, str(row["id"]))
    product_ids = list({str(i["product_id"]) for i in items})
    products = {
        str(p["id"]): p
        for p in (db().table("products").select("*").in_("id", product_ids).execute().data or [] if product_ids else [])
    }
    variant_ids = [str(i["variant_id"]) for i in items if i.get("variant_id")]
    variants = {
        str(v["id"]): v for v in (db().table("variants").select("*").in_("id", variant_ids).execute().data or [] if variant_ids else [])
    }
    links = links_for(product_ids)
    assets = assets_by_id([str(l["source_asset_id"]) for l in links])
    out = []
    for item in items:
        product = products.get(str(item["product_id"]))
        if product is None:
            continue
        variant = variants.get(str(item["variant_id"])) if item.get("variant_id") else None
        own = [
            l
            for l in links
            if str(l["product_id"]) == str(product["id"])
            and (l.get("variant_id") is None or (variant and str(l["variant_id"]) == str(variant["id"])))
        ]
        thumb_asset = assets.get(str(own[0]["source_asset_id"])) if own else None
        out.append(
            WorksetItem(
                id=str(item["id"]),
                productId=str(product["id"]),
                variantId=str(variant["id"]) if variant else None,
                title=product.get("title") or "",
                category=product.get("category") or "other",
                sku=variant.get("sku") if variant else None,
                variantKey=variant.get("variant_key") if variant else None,
                thumbnailUrl=storage.read_url(thumb_asset["storage_key"]) if thumb_asset else None,
                imageCount=len(own),
            )
        )
    return WorksetDetail(**_workset(row, len(items)).model_dump(), items=out)


@router.patch("/orgs/{org_id}/worksets/{workset_id}", response_model=WorksetDetail)
def update_workset(
    workset_id: str, payload: UpdateWorksetPayload, request: Request, ctx: OrgContext = Depends(get_org_context)
) -> WorksetDetail:
    authorize(ctx, "collections.manage")
    row = load_workset(ctx, workset_id)
    changes: dict[str, Any] = {}
    if payload.name is not None:
        changes["name"] = payload.name.strip()
    if payload.archived is not None:
        changes["archived_at"] = (row.get("archived_at") or now_iso()) if payload.archived else None
    if changes:
        changes["updated_at"] = now_iso()
        db().table("worksets").update(changes).eq("id", row["id"]).eq("org_id", ctx.org_id).execute()
        audit(ctx, "collection.updated", "workset", str(row["id"]), change=changes, request=request)
    return get_workset(workset_id, ctx)


@router.post("/orgs/{org_id}/worksets/{workset_id}/items", response_model=WorksetDetail)
def update_workset_items(
    workset_id: str, payload: WorksetItemsPayload, request: Request, ctx: OrgContext = Depends(get_org_context)
) -> WorksetDetail:
    authorize(ctx, "collections.manage")
    row = load_workset(ctx, workset_id)
    added = _add_items(ctx, row, _validate_refs(ctx, str(row["brand_id"]), payload.add))
    removed = 0
    remove_ids = [i for i in payload.remove if is_uuid(i)]
    if remove_ids:
        resp = db().table("workset_items").delete().eq("workset_id", row["id"]).eq("org_id", ctx.org_id).in_("id", remove_ids).execute()
        removed = len(resp.data or [])
    db().table("worksets").update({"updated_at": now_iso()}).eq("id", row["id"]).execute()
    if added or removed:
        audit(ctx, "collection.items_changed", "workset", str(row["id"]), change={"added": added, "removed": removed}, request=request)
    return get_workset(workset_id, ctx)
