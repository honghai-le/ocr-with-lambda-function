import json
from types import SimpleNamespace

import anthropic
import httpx2
import pytest

from domain.errors import OutputTruncatedError, VisionModelError
from domain.models import ContentType, TokenUsage, VisualInput, VisualKind
from infrastructure.claude.vision_model import FALLBACK_BETA, ClaudeVisionModel

REQUEST = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")


def block(kind, **fields):
    return SimpleNamespace(type=kind, **fields)


def message(content, stop_reason="end_turn", stop_details=None, model="claude-opus-5-5"):
    return SimpleNamespace(
        content=content,
        stop_reason=stop_reason,
        stop_details=stop_details,
        model=model,
        usage=SimpleNamespace(input_tokens=1000, output_tokens=200),
    )


def json_text(content_type, markdown="", description=""):
    payload = {"content_type": content_type, "markdown": markdown, "description": description}
    return block("text", text=json.dumps(payload))


class FakeMessages:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def stream(self, **params):
        self.calls.append(params)
        if isinstance(self.result, Exception):
            raise self.result
        result = self.result

        class Stream:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def get_final_message(self):
                return result

        return Stream()


class FakeClient:
    def __init__(self, result):
        self.messages = FakeMessages(result)
        self.beta = SimpleNamespace(messages=FakeMessages(result))


def model_for(result, enable_fallback=True):
    client = FakeClient(result)
    vision = ClaudeVisionModel(
        client, "claude-opus-5-5", effort="medium", max_output_tokens=64000, enable_fallback=enable_fallback
    )
    return vision, client


IMAGE = VisualInput(VisualKind.IMAGE, "image/png", b"\x89PNG", label="image")
PDF = VisualInput(VisualKind.PDF, "application/pdf", b"%PDF", label="pages 1-2", page_count=2)


def test_request_uses_structured_output_effort_and_fallback():
    vision, client = model_for(message([json_text("text", "Hello")]))
    vision.extract(PDF)

    [params] = client.beta.messages.calls
    assert params["model"] == "claude-opus-5-5"
    assert params["betas"] == [FALLBACK_BETA]
    assert params["fallbacks"] == "default"
    assert params["output_config"]["effort"] == "medium"
    assert params["output_config"]["format"]["type"] == "json_schema"
    assert "thinking" not in params
    source = params["messages"][0]["content"][0]
    assert source["type"] == "document"
    assert source["source"]["media_type"] == "application/pdf"


def test_fallback_can_be_disabled():
    vision, client = model_for(message([json_text("text", "Hello")]), enable_fallback=False)
    vision.extract(IMAGE)
    [params] = client.messages.calls
    assert "betas" not in params and "fallbacks" not in params
    assert params["messages"][0]["content"][0]["type"] == "image"


def test_parses_segment_and_skips_thinking_blocks():
    response = message([block("thinking", thinking=""), json_text("diagram", "- A → B", "A flowchart.")])
    segment = model_for(response)[0].extract(IMAGE)
    assert segment.content_type is ContentType.DIAGRAM
    assert (segment.markdown, segment.description) == ("- A → B", "A flowchart.")
    assert segment.usage == TokenUsage(1000, 200)
    assert segment.model == "claude-opus-5-5"


def test_text_before_a_fallback_block_is_discarded():
    response = message(
        [block("text", text='{"partial'), block("fallback"), json_text("table", "| a |")],
        model="claude-opus-5",
    )
    segment = model_for(response)[0].extract(IMAGE)
    assert segment.content_type is ContentType.TABLE
    assert segment.model == "claude-opus-5"


def test_refusal_becomes_unprocessable():
    response = message([], stop_reason="refusal", stop_details=SimpleNamespace(category="cyber"))
    segment = model_for(response)[0].extract(IMAGE)
    assert segment.content_type is ContentType.UNPROCESSABLE
    assert "declined" in segment.description


def test_empty_table_is_downgraded_to_unprocessable():
    segment = model_for(message([json_text("table", "  ")]))[0].extract(IMAGE)
    assert segment.content_type is ContentType.UNPROCESSABLE


def test_max_tokens_raises_truncated():
    with pytest.raises(OutputTruncatedError):
        model_for(message([block("text", text='{"content')], stop_reason="max_tokens"))[0].extract(PDF)


def test_invalid_json_raises():
    with pytest.raises(VisionModelError):
        model_for(message([block("text", text="not json")]))[0].extract(IMAGE)


@pytest.mark.parametrize(
    "error, retryable",
    [
        (anthropic.RateLimitError("slow down", response=httpx2.Response(429, request=REQUEST), body=None), True),
        (anthropic.InternalServerError("boom", response=httpx2.Response(500, request=REQUEST), body=None), True),
        (anthropic.AuthenticationError("bad key", response=httpx2.Response(401, request=REQUEST), body=None), False),
        (anthropic.APIConnectionError(request=REQUEST), True),
    ],
)
def test_api_errors_are_wrapped(error, retryable):
    with pytest.raises(VisionModelError) as caught:
        model_for(error)[0].extract(IMAGE)
    assert caught.value.retryable is retryable
