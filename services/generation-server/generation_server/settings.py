"""Environment configuration for the generation service."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any, Dict, Literal, Optional


def _env_flag(*names: str, default: bool = False) -> bool:
    for name in names:
        raw_value = os.getenv(name)
        if raw_value is None:
            continue
        value = raw_value.strip().lower()
        if value in {"1", "true", "yes", "on"}:
            return True
        if value in {"0", "false", "no", "off", ""}:
            return False
        raise RuntimeError(f"Invalid boolean value for {name}")
    return default


@dataclass(slots=True)
class Settings:
    """Runtime configuration derived from environment variables."""

    shared_secret: Optional[str]
    provider: Literal["comfyui", "google_gemini"]
    model_service_url: Optional[str]
    gcs_bucket: Optional[str]
    gcs_credentials: Optional[Dict[str, Any]]
    worker_concurrency: int
    job_look_concurrency: int
    callback_timeout: float
    callback_max_attempts: int
    callback_retry_delay: float
    result_poll_interval: float
    output_dir: str
    google_gemini_api_key: Optional[str]
    google_gemini_models: tuple[str, ...]
    google_gemini_timeout: float
    google_gemini_use_vertex_ai: bool
    google_cloud_project: Optional[str]
    google_cloud_location: Optional[str]
    google_gemini_max_retries: int = 4
    google_gemini_retry_initial_delay: float = 1.0
    google_gemini_retry_max_delay: float = 16.0
    google_gemini_retry_jitter: float = 0.25
    product_analysis_model: str = "gemini-3-flash-preview"
    product_analysis_timeout: float = 20.0

    @classmethod
    def from_env(cls) -> "Settings":
        shared_secret = os.getenv("GENERATION_SHARED_SECRET")

        raw_credentials = os.getenv("GCS_CREDENTIALS")
        gcs_credentials: Optional[Dict[str, Any]] = None
        if raw_credentials:
            try:
                gcs_credentials = json.loads(raw_credentials)
            except json.JSONDecodeError as exc:  # pragma: no cover - validated at boot
                raise RuntimeError("Invalid JSON for GCS_CREDENTIALS") from exc

        provider = os.getenv("GENERATION_PROVIDER", "comfyui").strip().lower() or "comfyui"
        if provider not in {"comfyui", "google_gemini"}:
            raise RuntimeError("Unsupported GENERATION_PROVIDER value")

        google_gemini_api_key = os.getenv("GOOGLE_GEMINI_API_KEY")
        google_gemini_models = tuple(
            model.strip()
            for model in os.getenv(
                "GOOGLE_GEMINI_MODELS",
                "gemini-3-pro-image,gemini-3.1-flash-image",
            ).split(",")
            if model.strip()
        )
        google_gemini_timeout = float(os.getenv("GOOGLE_GEMINI_TIMEOUT", "120"))
        google_gemini_use_vertex_ai = _env_flag(
            "GOOGLE_GEMINI_USE_VERTEX_AI",
            "GOOGLE_GENAI_USE_VERTEXAI",
        )
        google_cloud_project = os.getenv("GOOGLE_CLOUD_PROJECT")
        google_cloud_location = os.getenv("GOOGLE_CLOUD_LOCATION", "global").strip() or "global"

        if provider == "google_gemini":
            if google_gemini_use_vertex_ai:
                if not google_cloud_project:
                    raise RuntimeError(
                        "GOOGLE_CLOUD_PROJECT is required when Vertex AI is enabled for GENERATION_PROVIDER=google_gemini"
                    )
            elif not google_gemini_api_key:
                raise RuntimeError(
                    "GOOGLE_GEMINI_API_KEY is required when GENERATION_PROVIDER=google_gemini"
                )
            if not google_gemini_models:
                raise RuntimeError("GOOGLE_GEMINI_MODELS must contain at least one model")
        default_job_look_concurrency = "1"

        return cls(
            shared_secret=shared_secret,
            provider=provider,
            model_service_url=os.getenv("GENERATION_MODEL_SERVICE_URL"),
            gcs_bucket=os.getenv("GENERATION_MODEL_BUCKET"),
            gcs_credentials=gcs_credentials,
            worker_concurrency=max(1, int(os.getenv("GENERATION_WORKER_CONCURRENCY", "1"))),
            job_look_concurrency=max(
                1,
                int(
                    os.getenv(
                        "GENERATION_JOB_LOOK_CONCURRENCY",
                        default_job_look_concurrency,
                    )
                ),
            ),
            callback_timeout=float(os.getenv("GENERATION_CALLBACK_TIMEOUT", "15")),
            callback_max_attempts=max(1, int(os.getenv("GENERATION_CALLBACK_MAX_ATTEMPTS", "5"))),
            callback_retry_delay=max(0.0, float(os.getenv("GENERATION_CALLBACK_RETRY_DELAY", "1"))),
            result_poll_interval=float(os.getenv("GENERATION_RESULT_POLL", "0.5")),
            output_dir=os.getenv("GENERATION_OUTPUT_DIR", "./outputs"),
            google_gemini_api_key=google_gemini_api_key,
            google_gemini_models=google_gemini_models,
            google_gemini_timeout=google_gemini_timeout,
            google_gemini_use_vertex_ai=google_gemini_use_vertex_ai,
            google_cloud_project=google_cloud_project,
            google_cloud_location=google_cloud_location,
            google_gemini_max_retries=max(0, int(os.getenv("GOOGLE_GEMINI_MAX_RETRIES", "4"))),
            google_gemini_retry_initial_delay=max(
                0.0,
                float(os.getenv("GOOGLE_GEMINI_RETRY_INITIAL_DELAY", "1")),
            ),
            google_gemini_retry_max_delay=max(
                0.0,
                float(os.getenv("GOOGLE_GEMINI_RETRY_MAX_DELAY", "16")),
            ),
            google_gemini_retry_jitter=max(
                0.0,
                float(os.getenv("GOOGLE_GEMINI_RETRY_JITTER", "0.25")),
            ),
            product_analysis_model=_product_analysis_model(),
            product_analysis_timeout=max(
                1.0,
                float(os.getenv("GENERATION_PRODUCT_ANALYSIS_TIMEOUT", "20")),
            ),
        )


def get_settings() -> Settings:
    """Return cached settings instance."""

    global _SETTINGS
    if _SETTINGS is None:
        _SETTINGS = Settings.from_env()
    return _SETTINGS


_SETTINGS: Settings | None = None


def _product_analysis_model() -> str:
    """Vision model that reads jewelry references before generation; "off" disables it."""

    value = os.getenv("GENERATION_PRODUCT_ANALYSIS_MODEL", "gemini-3-flash-preview").strip()
    return "" if value.casefold() in {"", "off", "none", "false", "0"} else value
