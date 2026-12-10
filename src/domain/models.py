from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class FileType(str, Enum):
    IMAGE = "image"
    PDF = "pdf"
    SPREADSHEET = "spreadsheet"  # .xlsx / .xlsm
    CSV = "csv"


class ContentType(str, Enum):
    TABLE = "table"
    TEXT = "text"
    DIAGRAM = "diagram"
    MIXED = "mixed"
    UNPROCESSABLE = "unprocessable"


class VisualKind(str, Enum):
    IMAGE = "image"
    PDF = "pdf"


@dataclass(frozen=True)
class SourceFile:
    filename: str
    data: bytes


@dataclass(frozen=True)
class VisualInput:
    """A piece of visual content (image or PDF pages) that the vision model must read."""

    kind: VisualKind
    media_type: str
    data: bytes
    label: str  # where this came from, e.g. "pages 1-10"
    title: str | None = None  # heading shown in the final Markdown, if any
    first_page: int = 1
    page_count: int = 1


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int = 0
    output_tokens: int = 0

    def __add__(self, other: TokenUsage) -> TokenUsage:
        return TokenUsage(
            self.input_tokens + other.input_tokens,
            self.output_tokens + other.output_tokens,
        )


@dataclass(frozen=True)
class Segment:
    """Extracted content for one part of a file (a sheet, a page range, an image)."""

    content_type: ContentType
    markdown: str
    description: str = ""  # explanation for diagrams/mixed; reason when unprocessable
    label: str = ""
    title: str | None = None
    model: str | None = None  # None when extracted locally without an LLM
    usage: TokenUsage = field(default_factory=TokenUsage)


@dataclass(frozen=True)
class OcrResult:
    filename: str
    file_type: FileType
    content_type: ContentType
    markdown: str
    segments: tuple[Segment, ...]
    usage: TokenUsage

    @property
    def is_processable(self) -> bool:
        return self.content_type is not ContentType.UNPROCESSABLE
