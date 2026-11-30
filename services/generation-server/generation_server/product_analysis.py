"""Pre-generation analysis of uploaded jewelry references.

The image model follows generic instructions such as "keep the orientation
from the reference" poorly and drifts toward the most typical way a piece is
worn (e.g. turning an east-west pear stone north-south). A fast vision model
reads each reference first and states the concrete facts, which are then fed
to the image model both as the image's label and in the prompt.

The step is best-effort: any failure or timeout returns no analysis and the
generation proceeds exactly as before.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Literal, Sequence

from pydantic import BaseModel, Field

from .models import GenerationRequest
from .settings import Settings

logger = logging.getLogger(__name__)


RingStoneAxis = Literal["east-west", "north-south", "symmetric", "not-a-ring"]


class ProductAnalysis(BaseModel):
    # Field order matters: Gemini fills fields in schema order, so the
    # geometric reasoning is written before the orientation verdict.
    piece_count: int = Field(description="Number of separate jewelry pieces visible in the image.")
    shows_matching_pair: bool = Field(
        description="True only if the image shows two pieces intended to be worn as a pair."
    )
    description: str = Field(
        description="One factual sentence: piece type, metal colour and finish, stone shapes, "
        "setting type, and notable construction details."
    )
    ring_geometry_reasoning: str = Field(
        default="",
        description="Rings only (empty otherwise). Follow the steps in the instructions: where the "
        "finger hole is, which direction the finger axis runs in the photo, which direction the "
        "stone's long axis runs, and how those two directions relate.",
    )
    ring_stone_axis: RingStoneAxis = Field(
        default="not-a-ring",
        description="Rings only: the verdict that follows from ring_geometry_reasoning.",
    )
    worn_orientation: str = Field(
        description="One or two sentences, in terms of the wearer's body, stating exactly how the "
        "piece must sit when worn, consistent with ring_stone_axis for rings."
    )


_ANALYSIS_INSTRUCTION = """You are a jewelry product analyst. An image generator will place the jewelry in this photo on a model, and it must not change the product. Look only at the jewelry and report facts that are visible in the photo. Derive orientation from how the piece is constructed, never from how that kind of piece is usually worn.

RINGS — decide the center stone's setting direction with this procedure and write it in ring_geometry_reasoning:
1. Find the finger hole. The finger passes through it, so the FINGER AXIS is perpendicular to the flat plane the band's circle lies in. In a side or three-quarter view, the band runs from the head back around behind the stone; that left-to-right or front-to-back run of the band lies IN the ring's plane, so it is ACROSS the finger, not along it. The finger axis is the direction you would look straight through the hole.
2. Find the stone's long axis (the line from the rounded end to the point for a pear; the longest dimension for marquise, oval, emerald, or elongated cushion stones).
3. Compare them. If the stone's long axis lies in the ring's plane — parallel to the direction the band runs away behind the head — the stone is "east-west": worn sideways across the finger. If the stone's long axis is parallel to the finger axis — running along the width of the band, through-the-hole direction — it is "north-south": worn pointing along the finger toward the fingertip.
Common mistake to avoid: in a three-quarter product shot, a stone whose long axis runs the same way as the band receding behind it looks like it "points along the ring". That stone is EAST-WEST.
For round, square, or otherwise symmetric stones use "symmetric". For non-rings use "not-a-ring" and leave ring_geometry_reasoning empty.

worn_orientation, in wearer terms:
- Ring: restate the verdict, e.g. "EAST-WEST: the pear lies sideways across the finger, perpendicular to the finger's length, its point aimed toward the side of the finger." For pointed stones say where the point aims when worn.
- Pendant or necklace: where the bail or chain attaches, which end hangs down, and which face is the front.
- Watch: dial upright and readable on top of the wrist; which side of the case the crown is on.
- Bracelet, anklet, earring, brooch, cufflink: which way the focal elements face, hang, or point.
Never guess details that are not visible."""


_RING_AXIS_SENTENCES = {
    "east-west": (
        "Center stone set EAST-WEST: worn, it lies sideways across the finger, its long axis "
        "perpendicular to the finger's length. It must not point toward the fingertip."
    ),
    "north-south": (
        "Center stone set NORTH-SOUTH: worn, its long axis runs along the finger toward the "
        "fingertip. It must not lie sideways across the finger."
    ),
}


def _canonical_type(value: str | None) -> str:
    return str(value or "").strip().casefold()


def _skip_reason(request: GenerationRequest, settings: Settings) -> str | None:
    if not settings.product_analysis_model:
        return "disabled (GENERATION_PRODUCT_ANALYSIS_MODEL is off)"
    if settings.provider != "google_gemini":
        return f"provider is {settings.provider}, not google_gemini"
    task_type = _canonical_type(request.style.get("task_type") or request.model.slug)
    if task_type.startswith("pure-jewelry") or request.model.slug == "pure-jewelry":
        return "pure-jewelry request"
    return None


def _build_client(settings: Settings) -> object | None:
    from google import genai

    if settings.google_gemini_use_vertex_ai:
        if not settings.google_cloud_project:
            return None
        return genai.Client(
            vertexai=True,
            project=settings.google_cloud_project,
            location=settings.google_cloud_location or "global",
        )
    api_key = (settings.google_gemini_api_key or "").strip()
    return genai.Client(api_key=api_key) if api_key else None


def _analyze_one(
    client: object,
    model_name: str,
    image: bytes,
    mime_type: str,
    label: str,
) -> ProductAnalysis | None:
    from google.genai import types

    parts = [types.Part.from_bytes(data=image, mime_type=mime_type or "image/png")]
    if label:
        parts.append(types.Part.from_text(text=f"The user labelled this upload: {label}"))
    response = client.models.generate_content(  # type: ignore[attr-defined]
        model=model_name,
        contents=[types.Content(role="user", parts=parts)],
        config=types.GenerateContentConfig(
            system_instruction=_ANALYSIS_INSTRUCTION,
            response_mime_type="application/json",
            response_schema=ProductAnalysis,
            temperature=0.0,
        ),
    )
    text = getattr(response, "text", None)
    if not text:
        return None
    return ProductAnalysis(**json.loads(text))


async def analyze_product_images(
    *,
    request: GenerationRequest,
    settings: Settings,
    product_images: Sequence[bytes],
    product_image_mime_types: Sequence[str],
    product_image_labels: Sequence[str],
) -> list[ProductAnalysis | None]:
    """Analyze each uploaded reference. Returns one entry per image (None when unavailable)."""

    empty: list[ProductAnalysis | None] = [None] * len(product_images)
    reason = "no product images" if not product_images else _skip_reason(request, settings)
    if reason:
        logger.info("Product analysis skipped: %s", reason)
        return empty

    client = _build_client(settings)
    if client is None:
        logger.warning("Product analysis skipped: no Gemini credentials configured")
        return empty
    logger.info(
        "Product analysis starting: %s reference(s) with %s",
        len(product_images),
        settings.product_analysis_model,
    )

    async def _run(index: int) -> ProductAnalysis | None:
        try:
            return await asyncio.to_thread(
                _analyze_one,
                client,
                settings.product_analysis_model,
                product_images[index],
                product_image_mime_types[index] if index < len(product_image_mime_types) else "",
                product_image_labels[index] if index < len(product_image_labels) else "",
            )
        except Exception:  # noqa: BLE001 - best-effort enrichment
            logger.warning("Product analysis failed for reference %s", index + 1, exc_info=True)
            return None

    try:
        results = await asyncio.wait_for(
            asyncio.gather(*(_run(index) for index in range(len(product_images)))),
            timeout=settings.product_analysis_timeout,
        )
    except asyncio.TimeoutError:
        logger.warning("Product analysis timed out after %ss", settings.product_analysis_timeout)
        return empty

    for index, analysis in enumerate(results):
        if analysis is not None:
            logger.info("Product analysis for reference %s: %s", index + 1, analysis.model_dump_json())
    return list(results)


def _analysis_sentence(analysis: ProductAnalysis) -> str:
    pair = " The reference shows a matching pair." if analysis.shows_matching_pair else ""
    axis = _RING_AXIS_SENTENCES.get(analysis.ring_stone_axis)
    axis_text = f" {axis}" if axis else ""
    return (
        f"{analysis.description.strip()}{axis_text} Worn orientation: "
        f"{analysis.worn_orientation.strip()} "
        f"Separate pieces in this image: {analysis.piece_count}.{pair}"
    )


def apply_product_analysis_to_labels(
    labels: Sequence[str],
    analyses: Sequence[ProductAnalysis | None],
) -> list[str]:
    updated = list(labels)
    for index, analysis in enumerate(analyses):
        if analysis is None or index >= len(updated):
            continue
        base = updated[index] or f"Jewelry reference {index + 1}"
        updated[index] = f"{base}. Product analysis: {_analysis_sentence(analysis)}"
    return updated


def append_product_analysis(
    prompts: list[str],
    analyses: Sequence[ProductAnalysis | None],
) -> list[str]:
    entries = [
        f"Reference {index + 1}: {_analysis_sentence(analysis)}"
        for index, analysis in enumerate(analyses)
        if analysis is not None
    ]
    if not entries:
        return prompts
    directive = (
        "PRODUCT SPECIFICATION — read from the uploaded references before generation. These are "
        "facts about the product, not styling suggestions; the worn result must match them "
        "exactly, especially the worn orientation and the number of pieces. "
        + " ".join(entries)
    )
    return [f"{prompt}\n\n{directive}" for prompt in prompts]
