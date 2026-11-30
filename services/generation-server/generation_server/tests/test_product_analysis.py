import asyncio
from dataclasses import replace
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from generation_server import product_analysis, tasks
from generation_server.models import GenerationItem, GenerationUpload
from generation_server.product_analysis import ProductAnalysis
from generation_server.tests.test_tasks import _payload, _pure_jewelry_payload, _Runner, _settings

PEAR_EAST_WEST = ProductAnalysis(
    piece_count=1,
    shows_matching_pair=False,
    description="Yellow gold signet-style ring with a bezel-set pear diamond.",
    ring_geometry_reasoning="Band recedes left to right in the ring plane; the pear's long axis runs the same way.",
    ring_stone_axis="east-west",
    worn_orientation="EAST-WEST: the pear lies sideways across the finger, point aimed sideways.",
)


def _on_model_ring_payload():
    payload = _payload(
        model_image_uri="https://example.com/original-model.png",
        model_image_base64="bW9kZWwtaW1hZ2U=",
    )
    payload.request.items = [
        GenerationItem(id="item-1", type="Ring", size="Medium", uploadId="upload-1")
    ]
    return payload


@pytest.fixture
def fake_analysis(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []

    def _analyze_one(_client, model_name, _image, _mime, label):
        calls.append((model_name, label))
        return PEAR_EAST_WEST

    monkeypatch.setattr(product_analysis, "_build_client", lambda _settings: object())
    monkeypatch.setattr(product_analysis, "_analyze_one", _analyze_one)
    return calls


@pytest.mark.anyio
async def test_on_model_job_feeds_analysis_into_prompt_and_image_label(
    monkeypatch: pytest.MonkeyPatch,
    fake_analysis: list[tuple[str, str]],
) -> None:
    runner = _Runner()

    async def _safe_send_event(_settings, _job, _event):
        return None

    async def _resolve_model_image(_request, _settings):
        return b"model-image"

    monkeypatch.setattr(tasks, "get_settings", _settings)
    monkeypatch.setattr(tasks, "_get_runner", lambda: runner)
    monkeypatch.setattr(tasks, "safe_send_event", _safe_send_event)
    monkeypatch.setattr(tasks, "resolve_model_image", _resolve_model_image)

    await tasks.process_generation_job(_on_model_ring_payload())

    assert fake_analysis == [("gemini-3-flash-preview", "Jewelry reference 1: Medium Ring")]
    call = runner.calls[0]
    assert call["product_image_labels"][0].startswith("Jewelry reference 1: Medium Ring. Product analysis:")
    assert "EAST-WEST" in call["product_image_labels"][0]
    assert "PRODUCT SPECIFICATION" in call["prompt"]
    assert "Reference 1: Yellow gold signet-style ring" in call["prompt"]
    assert "Center stone set EAST-WEST" in call["prompt"]
    assert "It must not point toward the fingertip" in call["product_image_labels"][0]


@pytest.mark.anyio
async def test_analysis_skips_pure_jewelry(fake_analysis: list[tuple[str, str]]) -> None:
    payload = _pure_jewelry_payload()
    payload.request.items = [
        GenerationItem(id="item-1", type="Ring", size="Medium", uploadId="upload-1")
    ]

    results = await product_analysis.analyze_product_images(
        request=payload.request,
        settings=_settings(),
        product_images=[b"img"],
        product_image_mime_types=["image/png"],
        product_image_labels=["label"],
    )

    assert results == [None]
    assert fake_analysis == []


@pytest.mark.anyio
async def test_analysis_can_be_disabled(fake_analysis: list[tuple[str, str]]) -> None:
    results = await product_analysis.analyze_product_images(
        request=_on_model_ring_payload().request,
        settings=replace(_settings(), product_analysis_model=""),
        product_images=[b"img"],
        product_image_mime_types=["image/png"],
        product_image_labels=["label"],
    )

    assert results == [None]
    assert fake_analysis == []


@pytest.mark.anyio
async def test_analysis_failure_for_one_image_keeps_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _analyze_one(_client, _model, image, _mime, _label):
        if image == b"bad":
            raise RuntimeError("upstream error")
        return PEAR_EAST_WEST

    monkeypatch.setattr(product_analysis, "_build_client", lambda _settings: object())
    monkeypatch.setattr(product_analysis, "_analyze_one", _analyze_one)

    results = await product_analysis.analyze_product_images(
        request=_on_model_ring_payload().request,
        settings=_settings(),
        product_images=[b"bad", b"good"],
        product_image_mime_types=["image/png", "image/png"],
        product_image_labels=["", ""],
    )

    assert results == [None, PEAR_EAST_WEST]


@pytest.mark.anyio
async def test_analysis_timeout_returns_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    def _slow(*_args):
        time.sleep(1.5)
        return PEAR_EAST_WEST

    monkeypatch.setattr(product_analysis, "_build_client", lambda _settings: object())
    monkeypatch.setattr(product_analysis, "_analyze_one", _slow)

    results = await product_analysis.analyze_product_images(
        request=_on_model_ring_payload().request,
        settings=replace(_settings(), product_analysis_timeout=1.0),
        product_images=[b"img"],
        product_image_mime_types=["image/png"],
        product_image_labels=[""],
    )

    assert results == [None]


def test_prompt_and_labels_unchanged_without_analysis() -> None:
    assert product_analysis.append_product_analysis(["p"], [None]) == ["p"]
    assert product_analysis.apply_product_analysis_to_labels(["l"], [None]) == ["l"]


def test_symmetric_and_non_ring_analyses_add_no_axis_sentence() -> None:
    pendant = ProductAnalysis(
        piece_count=1,
        shows_matching_pair=False,
        description="Gold star pendant.",
        worn_orientation="Bail on top, star point up.",
    )

    prompts = product_analysis.append_product_analysis(["p"], [pendant])

    assert "EAST-WEST" not in prompts[0] and "NORTH-SOUTH" not in prompts[0]
    assert "Bail on top, star point up." in prompts[0]
