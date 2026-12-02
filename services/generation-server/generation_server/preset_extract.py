"""Mood board -> brand preset recipe suggestion for Gemzy Business.

A fast vision model reads 1-6 reference images (campaign shots, mood images)
and describes the shared visual language as a structured recipe. The result is
only a suggestion that the user edits before saving; when the model is
unavailable the caller gets available=false.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging

from pydantic import BaseModel, Field

from .product_analysis import _build_client
from .settings import Settings

logger = logging.getLogger(__name__)


class ExtractImage(BaseModel):
    base64: str
    mimeType: str = "image/jpeg"


class PresetExtractRequest(BaseModel):
    images: list[ExtractImage] = Field(min_length=1, max_length=6)


class _Lighting(BaseModel):
    direction: str = Field(description="Where the key light comes from, e.g. 'low side light from the left'.")
    softness: str = Field(description="Hard or soft, diffused or direct.")
    temperature: str = Field(description="Warm, neutral or cool; golden hour, daylight, etc.")


class _Model(BaseModel):
    persona: str = Field(description="Look and attitude of any people shown; empty when there are none.")
    wardrobe: str = Field(description="Clothing seen; empty when there are no people.")
    styling: str = Field(description="Hair, makeup, nails; empty when there are no people.")


class _ExtractedRecipe(BaseModel):
    mood: str = Field(description="3-6 words for the overall feeling.")
    palette: str = Field(description="The dominant colours in words.")
    paletteColors: list[str] = Field(description="3-6 dominant colours as #RRGGBB hex codes.")
    background: str = Field(description="Backdrop and setting.")
    surfaces: str = Field(description="Surfaces, materials and props the product sits on or near.")
    lighting: _Lighting
    framing: str = Field(description="How tight the crop is and where the subject sits.")
    composition: str = Field(description="Lines, balance, negative space.")
    depthOfField: str = Field(description="Shallow or deep focus.")
    lens: str = Field(description="Apparent lens, e.g. macro, 50mm, wide.")
    model: _Model
    postProcessing: str = Field(description="Colour grade, contrast, grain.")
    exclusions: list[str] = Field(description="Things that clearly never appear and should be avoided, max 8 short items.")


class _ModelVerdict(BaseModel):
    recipe: _ExtractedRecipe
    summary: str = Field(description="One sentence describing the shared look.")


class PresetExtractResponse(BaseModel):
    available: bool
    recipe: dict | None = None
    summary: str = ""


_INSTRUCTION = """You are an art director for a jewelry brand.
The images are a brand's mood board. Describe the SHARED visual language across them as a photography recipe
that a photographer could reuse for new jewelry product shots.
Rules:
- Describe style only: light, colour, setting, surfaces, framing, lens, grade, and how any people look.
- Never describe specific jewelry pieces, logos, text or brand names; those come from the product photos later.
- Keep every field short (under 20 words) and concrete. Leave a field empty rather than guessing.
- paletteColors are hex codes sampled from the dominant colours, most important first."""


def _extract_sync(client: object, model_name: str, request: PresetExtractRequest) -> _ModelVerdict | None:
    from google.genai import types

    parts = []
    for index, image in enumerate(request.images):
        parts.append(types.Part.from_text(text=f"MOOD IMAGE {index + 1}"))
        parts.append(types.Part.from_bytes(data=base64.b64decode(image.base64), mime_type=image.mimeType or "image/jpeg"))
    response = client.models.generate_content(  # type: ignore[attr-defined]
        model=model_name,
        contents=[types.Content(role="user", parts=parts)],
        config=types.GenerateContentConfig(
            system_instruction=_INSTRUCTION,
            response_mime_type="application/json",
            response_schema=_ModelVerdict,
            temperature=0.2,
        ),
    )
    text = getattr(response, "text", None)
    if not text:
        return None
    return _ModelVerdict(**json.loads(text))


async def extract(request: PresetExtractRequest, settings: Settings) -> PresetExtractResponse:
    if not settings.product_analysis_model or settings.provider != "google_gemini":
        return PresetExtractResponse(available=False, summary="Mood-board reading isn't configured.")
    client = _build_client(settings)
    if client is None:
        return PresetExtractResponse(available=False, summary="Mood-board reading isn't configured.")
    try:
        verdict = await asyncio.wait_for(
            asyncio.to_thread(_extract_sync, client, settings.product_analysis_model, request),
            timeout=max(10.0, settings.product_analysis_timeout * 3),
        )
    except Exception:  # noqa: BLE001 - suggestion only
        logger.warning("Preset extraction failed", exc_info=True)
        return PresetExtractResponse(available=False, summary="We couldn't read the mood board. Try again.")
    if verdict is None:
        return PresetExtractResponse(available=False, summary="We couldn't read the mood board. Try again.")
    return PresetExtractResponse(available=True, recipe=verdict.recipe.model_dump(), summary=verdict.summary)
