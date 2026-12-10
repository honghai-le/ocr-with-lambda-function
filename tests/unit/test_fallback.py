import pytest

from application.fallback import FallbackVisionModel
from domain.errors import OutputTruncatedError, VisionModelError
from domain.models import ContentType, Segment, VisualInput, VisualKind

VISUAL = VisualInput(VisualKind.IMAGE, "image/png", b"png", label="image")


class FakeModel:
    def __init__(self, model_id, error=None):
        self.model_id = model_id
        self.error = error
        self.calls = 0

    def extract(self, visual):
        self.calls += 1
        if self.error:
            raise self.error
        return Segment(ContentType.TEXT, f"from {self.model_id}", model=self.model_id)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_primary_result_is_used_when_it_works():
    primary, fallback = FakeModel("claude"), FakeModel("aws-textract")
    model = FallbackVisionModel(primary, fallback)
    assert model.extract(VISUAL).model == "claude"
    assert fallback.calls == 0
    assert model.model_id == "claude"


@pytest.mark.parametrize("retryable", [True, False])  # rate limit / outage, or bad key / no credit
def test_falls_back_when_primary_fails(retryable):
    primary = FakeModel("claude", VisionModelError("429 rate limit", retryable=retryable))
    fallback = FakeModel("aws-textract")
    segment = FallbackVisionModel(primary, fallback).extract(VISUAL)
    assert segment.model == "aws-textract"
    assert segment.markdown == "from aws-textract"


def test_primary_is_skipped_during_cooldown_then_retried():
    clock = Clock()
    primary = FakeModel("claude", VisionModelError("overloaded", retryable=True))
    fallback = FakeModel("aws-textract")
    model = FallbackVisionModel(primary, fallback, cooldown_seconds=60, clock=clock)

    model.extract(VISUAL)
    clock.now += 30
    model.extract(VISUAL)
    assert (primary.calls, fallback.calls) == (1, 2)

    clock.now += 31
    primary.error = None
    assert model.extract(VISUAL).model == "claude"
    assert primary.calls == 2


def test_zero_cooldown_tries_primary_every_time():
    primary = FakeModel("claude", VisionModelError("down", retryable=True))
    model = FallbackVisionModel(primary, FakeModel("aws-textract"), cooldown_seconds=0)
    model.extract(VISUAL)
    model.extract(VISUAL)
    assert primary.calls == 2


def test_truncation_is_left_to_the_use_case():
    primary = FakeModel("claude", OutputTruncatedError("too long"))
    fallback = FakeModel("aws-textract")
    with pytest.raises(OutputTruncatedError):
        FallbackVisionModel(primary, fallback).extract(VISUAL)
    assert fallback.calls == 0


def test_error_names_both_failures_when_fallback_fails_too():
    primary = FakeModel("claude", VisionModelError("Claude API error 529: overloaded", retryable=True))
    fallback = FakeModel("aws-textract", VisionModelError("AWS Textract error AccessDeniedException", retryable=False))
    with pytest.raises(VisionModelError) as caught:
        FallbackVisionModel(primary, fallback).extract(VISUAL)
    assert "overloaded" in str(caught.value) and "AccessDeniedException" in str(caught.value)
    assert caught.value.retryable is False
