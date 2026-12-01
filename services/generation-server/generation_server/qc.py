"""Advisory quality check for Gemzy Business outputs.

A fast vision model compares a generated image with the product references and
reports structured findings per check. The result is shown to reviewers as
warnings only: nothing is auto-approved or auto-blocked from it. Evaluation is
best effort; when the model is unavailable the caller gets available=false.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from typing import Literal

from pydantic import BaseModel, Field

from .product_analysis import _build_client
from .settings import Settings

logger = logging.getLogger(__name__)

EVALUATOR_VERSION = "qc-v1"

CheckName = Literal["jewelry_type_and_count", "metal_color", "stones", "shape_and_details", "visual_quality"]
CheckStatus = Literal["pass", "issue", "uncertain", "not_applicable"]
Severity = Literal["low", "medium", "high"]


class QcReference(BaseModel):
    base64: str
    mimeType: str = "image/png"


class QcEvaluateRequest(BaseModel):
    references: list[QcReference] = Field(min_length=1, max_length=4)
    output: QcReference
    category: str = "jewelry"
    shotType: str = ""


class QcFinding(BaseModel):
    check: CheckName
    status: CheckStatus
    severity: Severity = Field(description="How much a buyer would care if this is an issue.")
    note: str = Field(description="One short, concrete sentence. Empty when the check passes.")


class _ModelVerdict(BaseModel):
    findings: list[QcFinding]
    summary: str = Field(description="One sentence overall verdict for a reviewer.")


class QcEvaluateResponse(BaseModel):
    available: bool
    evaluatorVersion: str = EVALUATOR_VERSION
    findings: list[QcFinding] = Field(default_factory=list)
    summary: str = ""


_INSTRUCTION = """You are a strict jewelry product-fidelity reviewer for e-commerce imagery.
The first images are REFERENCE photos of the real product. The LAST image is a GENERATED image that must show the same product.
Compare only the jewelry. Report one finding for each check:
- jewelry_type_and_count: same kind of piece and the same number of pieces (a pair of earrings must stay a pair; a set keeps every piece).
- metal_color: same metal color and finish.
- stones: same stone count, shapes, colors and placement where visible.
- shape_and_details: same silhouette, setting, prongs, clasp, links and engravings where visible.
- visual_quality: no artifacts, warped anatomy, melted metal, extra text or cut-off jewelry in the generated image.
Rules: use "uncertain" when the detail is not visible enough to judge; never guess measurements; "not_applicable" when the check doesn't apply (for example no stones).
Severity "high" means a buyer would receive a visibly different product."""


def _evaluate_sync(client: object, model_name: str, request: QcEvaluateRequest) -> _ModelVerdict | None:
    from google.genai import types

    parts = []
    for index, ref in enumerate(request.references):
        parts.append(types.Part.from_text(text=f"REFERENCE {index + 1}"))
        parts.append(types.Part.from_bytes(data=base64.b64decode(ref.base64), mime_type=ref.mimeType or "image/png"))
    parts.append(
        types.Part.from_text(
            text=f"GENERATED image ({request.shotType or 'product'} shot, jewelry type: {request.category})"
        )
    )
    parts.append(types.Part.from_bytes(data=base64.b64decode(request.output.base64), mime_type=request.output.mimeType or "image/png"))
    response = client.models.generate_content(  # type: ignore[attr-defined]
        model=model_name,
        contents=[types.Content(role="user", parts=parts)],
        config=types.GenerateContentConfig(
            system_instruction=_INSTRUCTION,
            response_mime_type="application/json",
            response_schema=_ModelVerdict,
            temperature=0.0,
        ),
    )
    text = getattr(response, "text", None)
    if not text:
        return None
    return _ModelVerdict(**json.loads(text))


async def evaluate(request: QcEvaluateRequest, settings: Settings) -> QcEvaluateResponse:
    if not settings.product_analysis_model or settings.provider != "google_gemini":
        return QcEvaluateResponse(available=False, summary="Quality check isn't configured.")
    client = _build_client(settings)
    if client is None:
        return QcEvaluateResponse(available=False, summary="Quality check isn't configured.")
    try:
        verdict = await asyncio.wait_for(
            asyncio.to_thread(_evaluate_sync, client, settings.product_analysis_model, request),
            timeout=max(10.0, settings.product_analysis_timeout * 3),
        )
    except Exception:  # noqa: BLE001 - advisory only
        logger.warning("Quality check failed", exc_info=True)
        return QcEvaluateResponse(available=False, summary="Quality check didn't finish.")
    if verdict is None:
        return QcEvaluateResponse(available=False, summary="Quality check returned nothing.")
    seen: dict[str, QcFinding] = {}
    for finding in verdict.findings:
        seen.setdefault(finding.check, finding)
    return QcEvaluateResponse(available=True, findings=list(seen.values()), summary=verdict.summary)
