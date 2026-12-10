import threading

import pytest

from application.process_file import ProcessFileUseCase
from domain.errors import InvalidInputError, OutputTruncatedError, VisionModelError
from domain.models import (
    ContentType,
    FileType,
    Segment,
    SourceFile,
    TokenUsage,
    VisualInput,
    VisualKind,
)
from tests.factories import make_pdf


def visual(label: str, pages: int = 1, first_page: int = 1, title=None) -> VisualInput:
    return VisualInput(VisualKind.PDF, "application/pdf", b"x", label=label, title=title,
                       first_page=first_page, page_count=pages)


class FakeLoader:
    def __init__(self, items):
        self.items = items

    def load(self, source):
        return list(self.items)

    def split(self, item):
        if item.page_count < 2:
            return []
        half = item.page_count // 2
        return [
            visual(f"p{item.first_page}", half, item.first_page),
            visual(f"p{item.first_page + half}", item.page_count - half, item.first_page + half),
        ]


class FakeVisionModel:
    model_id = "fake-model"

    def __init__(self, responses=None, truncate_above_pages=None, error=None):
        self.responses = responses or {}
        self.truncate_above_pages = truncate_above_pages
        self.error = error
        self.calls = []
        self._lock = threading.Lock()

    def extract(self, item):
        with self._lock:
            self.calls.append(item.label)
        if self.error:
            raise self.error
        if self.truncate_above_pages and item.page_count > self.truncate_above_pages:
            raise OutputTruncatedError("too long")
        content_type, markdown = self.responses.get(item.label, (ContentType.TEXT, f"text of {item.label}"))
        return Segment(content_type, markdown, model="fake-model", usage=TokenUsage(10, 5))


def use_case(items, model):
    return ProcessFileUseCase({FileType.PDF: FakeLoader(items)}, model, max_concurrency=3)


PDF = SourceFile("doc.pdf", make_pdf(1))


def test_keeps_document_order_and_sums_usage():
    items = [visual("a"), Segment(ContentType.TABLE, "| local |", label="local"), visual("b")]
    result = use_case(items, FakeVisionModel()).execute(PDF)

    assert [s.label for s in result.segments] == ["a", "local", "b"]
    assert result.markdown == "text of a\n\n| local |\n\ntext of b\n"
    assert result.content_type is ContentType.MIXED
    assert result.usage == TokenUsage(20, 10)


def test_truncated_output_is_retried_in_smaller_parts():
    model = FakeVisionModel(truncate_above_pages=2)
    result = use_case([visual("all", pages=8)], model).execute(PDF)

    assert [s.label for s in result.segments] == ["p1", "p3", "p5", "p7"]
    assert all(s.content_type is ContentType.TEXT for s in result.segments)


def test_truncated_single_page_becomes_notice():
    result = use_case([visual("page 1")], FakeVisionModel(truncate_above_pages=0.5)).execute(PDF)
    assert result.content_type is ContentType.UNPROCESSABLE
    assert "too long" in result.markdown


def test_all_unprocessable():
    model = FakeVisionModel(responses={"a": (ContentType.UNPROCESSABLE, "")})
    result = use_case([visual("a")], model).execute(PDF)
    assert not result.is_processable
    assert "cannot be processed with OCR" in result.markdown


def test_model_errors_propagate():
    model = FakeVisionModel(error=VisionModelError("down", retryable=True))
    with pytest.raises(VisionModelError):
        use_case([visual("a"), visual("b")], model).execute(PDF)


def test_rejects_empty_file():
    with pytest.raises(InvalidInputError):
        use_case([], FakeVisionModel()).execute(SourceFile("doc.pdf", b""))
