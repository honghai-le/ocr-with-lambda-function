from __future__ import annotations

import base64
import json
import logging
from typing import Any

import anthropic

from domain.errors import OutputTruncatedError, VisionModelError
from domain.models import ContentType, Segment, TokenUsage, VisualInput, VisualKind
from infrastructure.claude.prompts import OUTPUT_SCHEMA, SYSTEM_PROMPT, build_user_instruction

logger = logging.getLogger(__name__)

# Server-side fallback: if the model declines a request for policy reasons, the API
# re-runs it on Anthropic's recommended fallback model inside the same call.
FALLBACK_BETA = "server-side-fallback-2026-07-01"
_TRUNCATION_STOP_REASONS = {"max_tokens", "model_context_window_exceeded"}


class ClaudeVisionModel:
    """VisionModel port implemented with the Anthropic Messages API.

    Uses structured outputs so every response is JSON matching OUTPUT_SCHEMA, and
    streaming so long transcriptions never hit HTTP timeouts.
    """

    def __init__(
        self,
        client: anthropic.Anthropic,
        model_id: str,
        *,
        effort: str,
        max_output_tokens: int,
        enable_fallback: bool,
    ) -> None:
        self._client = client
        self._model_id = model_id
        self._effort = effort
        self._max_output_tokens = max_output_tokens
        self._enable_fallback = enable_fallback

    @property
    def model_id(self) -> str:
        return self._model_id

    def extract(self, visual: VisualInput) -> Segment:
        params = self._request_params(visual)
        try:
            message = self._send(params)
        except anthropic.RateLimitError as exc:
            raise VisionModelError(f"Claude API rate limit reached: {exc.message}", retryable=True) from exc
        except anthropic.APIStatusError as exc:
            retryable = exc.status_code >= 500
            raise VisionModelError(
                f"Claude API error {exc.status_code}: {exc.message}", retryable=retryable
            ) from exc
        except anthropic.APIConnectionError as exc:
            raise VisionModelError(f"Could not reach the Claude API: {exc}", retryable=True) from exc
        except anthropic.APIError as exc:  # any other SDK failure, e.g. a malformed response
            raise VisionModelError(f"Claude API call failed: {exc}", retryable=False) from exc
        return self._to_segment(message, visual)

    def _request_params(self, visual: VisualInput) -> dict[str, Any]:
        encoded = base64.standard_b64encode(visual.data).decode("ascii")
        if visual.kind is VisualKind.PDF:
            source_block = {
                "type": "document",
                "source": {"type": "base64", "media_type": "application/pdf", "data": encoded},
            }
        else:
            source_block = {
                "type": "image",
                "source": {"type": "base64", "media_type": visual.media_type, "data": encoded},
            }
        return {
            "model": self._model_id,
            "max_tokens": self._max_output_tokens,
            "system": SYSTEM_PROMPT,
            "messages": [
                {
                    "role": "user",
                    "content": [source_block, {"type": "text", "text": build_user_instruction(visual)}],
                }
            ],
            "output_config": {
                "effort": self._effort,
                "format": {"type": "json_schema", "schema": OUTPUT_SCHEMA},
            },
        }

    def _send(self, params: dict[str, Any]) -> Any:
        if self._enable_fallback:
            stream = self._client.beta.messages.stream(**params, betas=[FALLBACK_BETA], fallbacks="default")
        else:
            stream = self._client.messages.stream(**params)
        with stream as events:
            return events.get_final_message()

    def _to_segment(self, message: Any, visual: VisualInput) -> Segment:
        usage = TokenUsage(message.usage.input_tokens or 0, message.usage.output_tokens or 0)
        served_by = message.model

        if message.stop_reason == "refusal":
            category = getattr(message.stop_details, "category", None) if message.stop_details else None
            logger.warning("Model declined %s (category=%s)", visual.label, category)
            return Segment(
                ContentType.UNPROCESSABLE,
                "",
                description="The model declined to process this content.",
                model=served_by,
                usage=usage,
            )
        if message.stop_reason in _TRUNCATION_STOP_REASONS:
            raise OutputTruncatedError(f"Output for {visual.label} hit the token limit.")

        payload = _parse_payload(_final_text(message.content))
        content_type = ContentType(payload["content_type"])
        markdown = str(payload.get("markdown") or "").strip()
        description = str(payload.get("description") or "").strip()

        # Guard against a processable label with nothing behind it.
        if content_type in (ContentType.TABLE, ContentType.TEXT) and not markdown:
            content_type = ContentType.UNPROCESSABLE
        elif content_type is not ContentType.UNPROCESSABLE and not (markdown or description):
            content_type = ContentType.UNPROCESSABLE
        if content_type is ContentType.UNPROCESSABLE:
            markdown = ""

        return Segment(content_type, markdown, description=description, model=served_by, usage=usage)


def _final_text(content: list[Any]) -> str:
    """Join the text blocks written by the model that finished the turn.

    With server-side fallback, a `fallback` block marks where another model took over;
    any text before it came from the model that declined, so it is discarded.
    """
    parts: list[str] = []
    for block in content:
        if block.type == "fallback":
            parts = []
        elif block.type == "text":
            parts.append(block.text)
    return "".join(parts)


def _parse_payload(text: str) -> dict[str, Any]:
    try:
        payload = json.loads(text)
        ContentType(payload["content_type"])
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        raise VisionModelError(f"Claude returned an unexpected response format: {exc}", retryable=True) from exc
    return payload
