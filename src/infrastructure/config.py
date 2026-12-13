"""Settings read from environment variables (Lambda configuration).

The model is chosen by the OCR_MODEL feature flag ("opus" or "sonnet"). Each alias
maps to a model ID that can itself be overridden, so a new model release needs a
configuration change, not a code change.

OCR_FALLBACK ("textract" or "none") picks what reads the file when Claude fails.

CONTENT_ROUTING ("auto" or "off") decides whether PDF pages are classified first, so
only the pages that need a vision model are sent to Claude. CHART_FORMAT ("table" or
"chartjs") is how charts read from a workbook's own XML are written. See src/README.md.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

DEFAULT_MODEL_IDS = {
    "opus": "claude-opus-5-5",
    "sonnet": "claude-sonnet-5-5",
}
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
FALLBACK_ENGINES = ("textract", "none")
CONTENT_ROUTING_MODES = ("auto", "off")
CHART_FORMATS = ("table", "chartjs")


class ConfigurationError(ValueError):
    pass


@dataclass(frozen=True)
class Settings:
    model_flag: str
    model_id: str
    effort: str
    max_output_tokens: int
    enable_fallback: bool
    request_timeout_seconds: float
    max_retries: int
    max_concurrency: int
    pdf_pages_per_chunk: int
    pdf_max_chunk_bytes: int
    max_pages: int
    max_input_bytes: int
    image_max_long_edge: int
    image_max_bytes: int
    output_bucket: str | None
    output_prefix: str
    api_key_secret_id: str | None
    log_level: str
    ocr_fallback: str = "textract"
    fallback_cooldown_seconds: int = 60
    textract_region: str | None = None
    content_routing: str = "auto"
    chart_format: str = "table"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env
        model_flag = env.get("OCR_MODEL", "opus").strip().lower()
        if model_flag not in DEFAULT_MODEL_IDS:
            raise ConfigurationError(
                f"OCR_MODEL must be one of {sorted(DEFAULT_MODEL_IDS)}, got '{model_flag}'."
            )
        model_id = env.get(f"CLAUDE_{model_flag.upper()}_MODEL_ID") or DEFAULT_MODEL_IDS[model_flag]

        effort = env.get("CLAUDE_EFFORT", "medium").strip().lower()
        if effort not in EFFORT_LEVELS:
            raise ConfigurationError(f"CLAUDE_EFFORT must be one of {EFFORT_LEVELS}, got '{effort}'.")

        ocr_fallback = env.get("OCR_FALLBACK", "textract").strip().lower()
        if ocr_fallback not in FALLBACK_ENGINES:
            raise ConfigurationError(f"OCR_FALLBACK must be one of {FALLBACK_ENGINES}, got '{ocr_fallback}'.")

        content_routing = _choice(env, "CONTENT_ROUTING", "auto", CONTENT_ROUTING_MODES)
        chart_format = _choice(env, "CHART_FORMAT", "table", CHART_FORMATS)

        return cls(
            model_flag=model_flag,
            model_id=model_id,
            effort=effort,
            max_output_tokens=_int(env, "CLAUDE_MAX_OUTPUT_TOKENS", 64000),
            enable_fallback=_bool(env, "CLAUDE_ENABLE_FALLBACK", True),
            request_timeout_seconds=float(env.get("CLAUDE_TIMEOUT_SECONDS", "600")),
            max_retries=_int(env, "CLAUDE_MAX_RETRIES", 2),
            max_concurrency=_int(env, "MAX_CONCURRENCY", 4),
            pdf_pages_per_chunk=_int(env, "PDF_PAGES_PER_CHUNK", 10),
            # The API caps a request at 32 MB and base64 adds a third, so stay near 20 MB raw.
            pdf_max_chunk_bytes=_int(env, "PDF_MAX_CHUNK_BYTES", 20_000_000),
            max_pages=_int(env, "MAX_PAGES", 200),
            max_input_bytes=_int(env, "MAX_INPUT_BYTES", 50_000_000),
            image_max_long_edge=_int(env, "IMAGE_MAX_LONG_EDGE", 2576),
            image_max_bytes=_int(env, "IMAGE_MAX_BYTES", 3_750_000),
            output_bucket=env.get("OUTPUT_BUCKET") or None,
            output_prefix=env.get("OUTPUT_PREFIX", "ocr-output/"),
            api_key_secret_id=env.get("ANTHROPIC_API_KEY_SECRET_ID") or None,
            log_level=env.get("LOG_LEVEL", "INFO").upper(),
            ocr_fallback=ocr_fallback,
            fallback_cooldown_seconds=_int(env, "FALLBACK_COOLDOWN_SECONDS", 60, minimum=0),
            textract_region=env.get("TEXTRACT_REGION") or None,
            content_routing=content_routing,
            chart_format=chart_format,
        )


def _choice(env: Mapping[str, str], name: str, default: str, choices: tuple[str, ...]) -> str:
    value = (env.get(name) or default).strip().lower()
    if value not in choices:
        raise ConfigurationError(f"{name} must be one of {choices}, got '{value}'.")
    return value


def _int(env: Mapping[str, str], name: str, default: int, *, minimum: int = 1) -> int:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be an integer, got '{raw}'.") from exc
    if value < minimum:
        raise ConfigurationError(f"{name} must be at least {minimum}, got {value}.")
    return value


def _bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")
