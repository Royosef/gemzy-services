import asyncio
from types import SimpleNamespace

from generation_server import preset_extract
from generation_server.preset_extract import ExtractImage, PresetExtractRequest, _ExtractedRecipe, _ModelVerdict


def _request() -> PresetExtractRequest:
    return PresetExtractRequest(images=[ExtractImage(base64="aGVsbG8=")])


def test_unconfigured_returns_unavailable():
    settings = SimpleNamespace(product_analysis_model="", provider="google_gemini", product_analysis_timeout=5)
    result = asyncio.run(preset_extract.extract(_request(), settings))
    assert result.available is False


def test_model_verdict_becomes_recipe(monkeypatch):
    settings = SimpleNamespace(product_analysis_model="m", provider="google_gemini", product_analysis_timeout=5)
    recipe = _ExtractedRecipe(
        mood="calm",
        palette="sand",
        paletteColors=["#EEDDCC"],
        background="stone",
        surfaces="linen",
        lighting={"direction": "left", "softness": "soft", "temperature": "warm"},
        framing="tight",
        composition="centered",
        depthOfField="shallow",
        lens="macro",
        model={"persona": "", "wardrobe": "", "styling": ""},
        postProcessing="clean",
        exclusions=["text"],
    )
    monkeypatch.setattr(preset_extract, "_build_client", lambda _s: object())
    monkeypatch.setattr(preset_extract, "_extract_sync", lambda *_a: _ModelVerdict(recipe=recipe, summary="Warm and calm."))
    result = asyncio.run(preset_extract.extract(_request(), settings))
    assert result.available is True
    assert result.recipe["lighting"]["direction"] == "left"
    assert result.summary == "Warm and calm."
