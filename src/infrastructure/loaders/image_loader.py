from __future__ import annotations

from application.ports import WorkItem
from domain.models import FileType, SourceFile, VisualInput, VisualKind
from domain.routing import ContentKind, DocumentPlan, PlanUnit, Route
from infrastructure.loaders.image_normalizer import ImageNormalizer


class ImageLoader:
    """Images (including multi-page TIFF scans) go to the vision model page by page."""

    def __init__(self, normalizer: ImageNormalizer) -> None:
        self._normalizer = normalizer

    def load(self, source: SourceFile) -> list[WorkItem]:
        frames = self._normalizer.normalize(source.data)
        if len(frames) == 1:
            frame = frames[0]
            return [VisualInput(VisualKind.IMAGE, frame.media_type, frame.data, label="image")]
        total = len(frames)
        return [
            VisualInput(
                VisualKind.IMAGE,
                frame.media_type,
                frame.data,
                label=f"page {number} of {total}",
                first_page=number,
            )
            for number, frame in enumerate(frames, start=1)
        ]

    def plan(self, source: SourceFile) -> DocumentPlan:
        unit = PlanUnit("image", ContentKind.PICTURE, Route.VISION, "a picture holds only pixels")
        return DocumentPlan(source.filename, FileType.IMAGE, (unit,))

    def split(self, visual: VisualInput) -> list[VisualInput]:
        return []
