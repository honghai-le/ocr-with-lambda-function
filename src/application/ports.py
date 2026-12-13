"""Interfaces the application needs from the outside world. Infrastructure implements them."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol, Union

from domain.models import Segment, SourceFile, VisualInput
from domain.routing import DocumentPlan

# A loader returns content it could extract locally (Segment) or content the
# vision model must read (VisualInput), in document order.
WorkItem = Union[Segment, VisualInput]


class DocumentLoader(Protocol):
    def load(self, source: SourceFile) -> list[WorkItem]:
        """Break a file into ordered work items."""
        ...

    def split(self, visual: VisualInput) -> list[VisualInput]:
        """Split a visual input into smaller parts, or return [] if it cannot be split.

        Used when the model's output for one input would exceed its token limit.
        """
        ...


class DocumentPlanner(Protocol):
    def plan(self, source: SourceFile) -> DocumentPlan:
        """Say how each part of the file would be read, without reading it (no model call)."""
        ...


class VisionModel(Protocol):
    @property
    def model_id(self) -> str: ...

    def extract(self, visual: VisualInput) -> Segment:
        """Read one visual input and return its content.

        Raises OutputTruncatedError when the output would exceed the token limit and
        VisionModelError when the model cannot be reached.
        """
        ...


@dataclass(frozen=True)
class ObjectLocation:
    bucket: str
    key: str


class FileStorage(Protocol):
    def read(self, location: ObjectLocation, *, max_bytes: int) -> bytes: ...

    def write(
        self,
        location: ObjectLocation,
        content: bytes,
        *,
        content_type: str,
        metadata: Mapping[str, str] | None = None,
    ) -> None: ...
