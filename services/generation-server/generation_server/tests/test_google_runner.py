import asyncio
import base64
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.append(str(Path(__file__).resolve().parents[2]))
from generation_server import google_runner
from generation_server.google_runner import GoogleGeminiError, GoogleGeminiRunner


class StubBlob:
    def __init__(self, *, mime_type, data):
        self.mime_type = mime_type
        self.data = data


class StubPart:
    def __init__(self, text=None, inline_data=None):
        self.text = text
        self.inline_data = inline_data


class StubContent:
    def __init__(self, *, role, parts):
        self.role = role
        self.parts = list(parts)


class StubGenerationConfig:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


class StubImageConfig:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


class StubThinkingConfig:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


google_runner.genai_types = SimpleNamespace(  # type: ignore[attr-defined]
    Blob=StubBlob,
    Part=StubPart,
    Content=StubContent,
    GenerateContentConfig=StubGenerationConfig,
    ImageConfig=StubImageConfig,
    ThinkingConfig=StubThinkingConfig,
)


class DummyInlineData:
    def __init__(self, data):
        self.data = data


class DummyPart:
    def __init__(self, inline_data=None, text=None):
        self.inline_data = inline_data
        self.text = text


class DummyContent:
    def __init__(self, parts):
        self.parts = parts


class DummyCandidate:
    def __init__(self, parts):
        self.content = DummyContent(parts)


class DummyResponse:
    def __init__(self, parts, *, response_parts=None, prompt_feedback=None):
        self.candidates = [DummyCandidate(parts)]
        self.parts = response_parts
        self.prompt_feedback = prompt_feedback


class DummyModels:
    def __init__(self, client):
        self._client = client

    def generate_content(self, *, model, contents, config):
        self._client.calls.append(
            {
                "model": model,
                "contents": contents,
                "config": config,
            }
        )
        response = self._client.response
        if isinstance(response, list):
            if not response:
                raise AssertionError("response sequence exhausted")
            current = response.pop(0)
        else:
            current = response
        if isinstance(current, Exception):
            raise current
        return current


class DummyClient:
    def __init__(self, response):
        self.calls = []
        self.response = response
        self.models = DummyModels(self)


class FakeClientError(Exception):
    def __init__(self, code, message, *, retry_after=None):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


def test_generate_returns_bytes():
    response = DummyResponse([DummyPart(inline_data=DummyInlineData(b"image-bytes"))])
    client = DummyClient(response)

    runner = GoogleGeminiRunner(
        api_key="secret",
        model="gemini-test",
        client=client,
    )

    result = asyncio.run(
        runner.generate(
            prompt="prompt",
            negative_prompt="no",
            product_images=[b"foo"],
            model_image=b"bar",
            product_image_mime_types=["image/jpeg"],
            model_image_mime_type="image/png",
            aspect="1:1",
            look_index=1,
        )
    )

    assert result == b"image-bytes"
    assert client.calls[0]["model"] == "gemini-test"
    assert client.calls[0]["contents"][0].parts[0].text == "prompt"
    assert client.calls[0]["config"].kwargs["response_modalities"] == ["IMAGE"]
    assert client.calls[0]["config"].kwargs["image_config"].kwargs["output_mime_type"] == "image/png"



@pytest.mark.parametrize("image_size", ["1K", "2K", "4K"])
def test_generate_requests_the_chosen_output_size(image_size):
    response = DummyResponse([DummyPart(inline_data=DummyInlineData(b"image-bytes"))])
    client = DummyClient(response)
    runner = GoogleGeminiRunner(api_key="secret", model="gemini-test", client=client)

    asyncio.run(
        runner.generate(
            prompt="prompt",
            negative_prompt="",
            product_images=[],
            model_image=b"",
            aspect="4:5",
            look_index=0,
            image_size=image_size,
        )
    )

    image_config = client.calls[0]["config"].kwargs["image_config"].kwargs
    assert image_config["image_size"] == image_size
    assert image_config["aspect_ratio"] == "4:5"


def test_generate_without_size_leaves_the_gemini_default():
    response = DummyResponse([DummyPart(inline_data=DummyInlineData(b"image-bytes"))])
    client = DummyClient(response)
    runner = GoogleGeminiRunner(api_key="secret", model="gemini-test", client=client)

    asyncio.run(
        runner.generate(
            prompt="prompt",
            negative_prompt="",
            product_images=[],
            model_image=b"",
            aspect="1:1",
            look_index=0,
        )
    )

    assert "image_size" not in client.calls[0]["config"].kwargs["image_config"].kwargs

def test_generate_round_robins_configured_models():
    response = DummyResponse([DummyPart(inline_data=DummyInlineData(b"image-bytes"))])
    client = DummyClient(response)
    runner = GoogleGeminiRunner(
        api_key="secret",
        models=("gemini-3-pro-image", "gemini-nano-banana-2.1"),
        client=client,
    )

    async def _generate_three() -> None:
        for _ in range(3):
            await runner.generate(
                prompt="same prompt",
                negative_prompt="",
                product_images=[],
                model_image=b"",
                aspect="1:1",
                look_index=0,
            )

    asyncio.run(_generate_three())

    assert [call["model"] for call in client.calls] == [
        "gemini-3-pro-image",
        "gemini-nano-banana-2.1",
        "gemini-3-pro-image",
    ]
    assert "thinking_config" not in client.calls[0]["config"].kwargs
    assert client.calls[1]["config"].kwargs["thinking_config"].kwargs == {
        "thinking_level": "HIGH"
    }
    assert "thinking_config" not in client.calls[2]["config"].kwargs


def test_generate_labels_jewelry_and_model_references_separately():
    response = DummyResponse([DummyPart(inline_data=DummyInlineData(b"image-bytes"))])
    client = DummyClient(response)

    runner = GoogleGeminiRunner(
        api_key="secret",
        model="gemini-test",
        client=client,
    )

    asyncio.run(
        runner.generate(
            prompt="prompt",
            negative_prompt="no",
            product_images=[b"foo"],
            model_image=b"bar",
            product_image_mime_types=["image/jpeg"],
            product_image_labels=["Jewelry reference 1: Small Necklace"],
            model_image_mime_type="image/png",
            aspect="1:1",
            look_index=0,
        )
    )

    parts = client.calls[0]["contents"][0].parts
    texts = [part.text for part in parts if getattr(part, "text", None)]
    blobs = [part.inline_data for part in parts if getattr(part, "inline_data", None)]

    assert any(
        "ignore them" in text and "jewelry/product inputs only" in text
        for text in texts
    )
    assert any(
        "immutable product specification" in text
        and "exact count, order, spacing" in text
        and "product fidelity wins" in text
        and "two non-identical earrings" in text
        and "LEFT EAR has exactly one product earring" in text
        and "strict [1 left, 1 right] distribution" in text
        and "never place both designs on the same ear" in text
        and "selected size as authoritative for physical worn scale" in text
        and "source image's crop or pixel size" in text
        and "scale each distinct piece independently" in text
        and "never fuse, group, or co-locate separate pieces" in text
        and "scale never overrides the one-earring-per-ear grid" in text
        for text in texts
    )
    assert any(
        "authoritative model/persona reference" in text
        and "Do not borrow persona traits" in text
        for text in texts
    )
    assert any(
        text.startswith("Jewelry reference 1: Small Necklace.")
        and "immediately following image" in text
        for text in texts
    )
    assert len(blobs) == 2
    assert blobs[0].mime_type == "image/jpeg"
    assert blobs[0].data == b"foo"
    assert blobs[1].mime_type == "image/png"
    assert blobs[1].data == b"bar"


def test_generate_without_model_image_still_labels_jewelry_references():
    response = DummyResponse([DummyPart(inline_data=DummyInlineData(b"image-bytes"))])
    client = DummyClient(response)

    runner = GoogleGeminiRunner(
        api_key="secret",
        model="gemini-test",
        client=client,
    )

    asyncio.run(
        runner.generate(
            prompt="prompt",
            negative_prompt="",
            product_images=[b"foo"],
            model_image=b"",
            product_image_mime_types=["image/jpeg"],
            product_image_labels=["Jewelry reference 1: Medium Ring"],
            aspect="1:1",
            look_index=0,
        )
    )

    texts = [
        part.text
        for part in client.calls[0]["contents"][0].parts
        if getattr(part, "text", None)
    ]

    assert not any("authoritative model/persona reference" in text for text in texts)
    assert any("jewelry/product inputs only" in text for text in texts)
    assert any("Jewelry reference 1: Medium Ring" in text for text in texts)


def test_generate_keeps_multiple_jewelry_labels_adjacent_to_their_images():
    response = DummyResponse([DummyPart(inline_data=DummyInlineData(b"image-bytes"))])
    client = DummyClient(response)
    runner = GoogleGeminiRunner(
        api_key="secret",
        model="gemini-test",
        client=client,
    )

    asyncio.run(
        runner.generate(
            prompt="prompt",
            negative_prompt="",
            product_images=[b"necklace", b"ring"],
            model_image=b"",
            product_image_mime_types=["image/jpeg", "image/png"],
            product_image_labels=[
                "Jewelry reference 1: Small Necklace",
                "Jewelry reference 2: Medium Ring",
            ],
            aspect="1:1",
            look_index=0,
        )
    )

    parts = client.calls[0]["contents"][0].parts
    necklace_label_index = next(
        index
        for index, part in enumerate(parts)
        if (getattr(part, "text", "") or "").startswith(
            "Jewelry reference 1: Small Necklace."
        )
    )
    ring_label_index = next(
        index
        for index, part in enumerate(parts)
        if (getattr(part, "text", "") or "").startswith(
            "Jewelry reference 2: Medium Ring."
        )
    )

    assert parts[necklace_label_index + 1].inline_data.data == b"necklace"
    assert parts[ring_label_index + 1].inline_data.data == b"ring"


def test_generate_reads_top_level_response_parts():
    response = DummyResponse(
        [],
        response_parts=[DummyPart(inline_data=DummyInlineData(b"top-level-image"))],
    )
    client = DummyClient(response)

    runner = GoogleGeminiRunner(
        api_key="secret",
        model="gemini-test",
        client=client,
    )

    result = asyncio.run(
        runner.generate(
            prompt="prompt",
            negative_prompt="",
            product_images=[],
            model_image=b"",
            aspect="1:1",
            look_index=0,
        )
    )

    assert result == b"top-level-image"


def test_generate_missing_payload_raises():
    response = DummyResponse([DummyPart(text="no image here")])
    client = DummyClient(response)

    runner = GoogleGeminiRunner(
        api_key="secret",
        model="gemini-test",
        client=client,
    )

    with pytest.raises(GoogleGeminiError):
        asyncio.run(
            runner.generate(
                prompt="prompt",
                negative_prompt="no",
                product_images=[],
                model_image=b"bar",
                aspect="4:5",
                look_index=1,
            )
        )


def test_generate_does_not_decode_prompt_text_as_an_image():
    response = DummyResponse(
        [
            DummyPart(
                text="Hereisacloseupstudioshotofthewomanfromtheimagewearingtheringfromtheimage"
            )
        ]
    )
    runner = GoogleGeminiRunner(
        api_key="secret",
        model="gemini-test",
        client=DummyClient(response),
    )

    with pytest.raises(GoogleGeminiError, match="did not include an image"):
        asyncio.run(
            runner.generate(
                prompt="prompt",
                negative_prompt="",
                product_images=[],
                model_image=b"",
                aspect="4:5",
                look_index=0,
            )
        )


def test_generate_retries_retryable_quota_errors(monkeypatch: pytest.MonkeyPatch):
    response = DummyResponse([DummyPart(inline_data=DummyInlineData(b"image-bytes"))])
    client = DummyClient(
        [
            FakeClientError(429, "429 RESOURCE_EXHAUSTED", retry_after=0.5),
            response,
        ]
    )
    sleep_calls: list[float] = []

    monkeypatch.setattr(google_runner.time, "sleep", lambda delay: sleep_calls.append(delay))
    monkeypatch.setattr(google_runner.random, "uniform", lambda low, high: high)

    runner = GoogleGeminiRunner(
        api_key="secret",
        model="gemini-test",
        max_retries=2,
        client=client,
    )

    result = asyncio.run(
        runner.generate(
            prompt="prompt",
            negative_prompt="",
            product_images=[],
            model_image=b"",
            aspect="1:1",
            look_index=0,
        )
    )

    assert result == b"image-bytes"
    assert len(client.calls) == 2
    assert sleep_calls == [0.625]


def test_generate_does_not_retry_non_retryable_errors(monkeypatch: pytest.MonkeyPatch):
    client = DummyClient([FakeClientError(400, "400 INVALID_ARGUMENT")])
    sleep_calls: list[float] = []

    monkeypatch.setattr(google_runner.time, "sleep", lambda delay: sleep_calls.append(delay))

    runner = GoogleGeminiRunner(
        api_key="secret",
        model="gemini-test",
        max_retries=2,
        client=client,
    )

    with pytest.raises(FakeClientError):
        asyncio.run(
            runner.generate(
                prompt="prompt",
                negative_prompt="",
                product_images=[],
                model_image=b"",
                aspect="1:1",
                look_index=0,
            )
        )

    assert len(client.calls) == 1
    assert sleep_calls == []


def test_generate_blocked_payload_includes_feedback():
    prompt_feedback = SimpleNamespace(
        block_reason="SAFETY",
        block_reason_message="Image generation blocked by policy",
    )
    response = DummyResponse([], prompt_feedback=prompt_feedback)
    client = DummyClient(response)

    runner = GoogleGeminiRunner(
        api_key="secret",
        model="gemini-test",
        client=client,
    )

    with pytest.raises(GoogleGeminiError, match="SAFETY"):
        asyncio.run(
            runner.generate(
                prompt="prompt",
                negative_prompt="",
                product_images=[],
                model_image=b"",
                aspect="1:1",
                look_index=0,
            )
        )


def test_encode_base64():
    runner = GoogleGeminiRunner(
        api_key="secret",
        model="gemini-test",
        client=DummyClient(DummyResponse([])),
    )

    assert runner.encode_base64(b"test") == base64.b64encode(b"test").decode("utf-8")


def test_vertex_ai_requires_project():
    with pytest.raises(ValueError, match="vertex_project"):
        GoogleGeminiRunner(
            api_key=None,
            model="gemini-test",
            use_vertex_ai=True,
            vertex_location="global",
            client=DummyClient(DummyResponse([])),
        )


def test_vertex_ai_client_uses_project_and_location(monkeypatch: pytest.MonkeyPatch):
    captured: list[dict[str, object]] = []

    class FakeClientFactory:
        def __call__(self, **kwargs):
            captured.append(kwargs)
            return DummyClient(DummyResponse([]))

    monkeypatch.setattr(google_runner, "genai", SimpleNamespace(Client=FakeClientFactory()))

    GoogleGeminiRunner(
        api_key=None,
        model="gemini-test",
        use_vertex_ai=True,
        vertex_project="demo-project",
        vertex_location="global",
    )

    assert captured == [
        {
            "vertexai": True,
            "project": "demo-project",
            "location": "global",
        }
    ]
