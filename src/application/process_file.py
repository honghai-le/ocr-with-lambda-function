from __future__ import annotations

import logging
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from functools import reduce

from domain.composition import compose_markdown, overall_content_type
from domain.errors import InvalidInputError, OutputTruncatedError, UnsupportedFileTypeError
from domain.file_type import detect_file_type
from domain.models import (
    ContentType,
    FileType,
    OcrResult,
    Segment,
    SourceFile,
    TokenUsage,
    VisualInput,
)
from application.ports import DocumentLoader, VisionModel, WorkItem

logger = logging.getLogger(__name__)


class ProcessFileUseCase:
    """Turn any supported file into one Markdown document."""

    def __init__(
        self,
        loaders: Mapping[FileType, DocumentLoader],
        vision_model: VisionModel,
        *,
        max_concurrency: int = 4,
    ) -> None:
        self._loaders = dict(loaders)
        self._vision_model = vision_model
        self._max_concurrency = max(1, max_concurrency)

    def execute(self, source: SourceFile) -> OcrResult:
        if not source.filename.strip():
            raise InvalidInputError("A filename is required.")
        if not source.data:
            raise InvalidInputError("The file is empty.")

        file_type = detect_file_type(source.filename, source.data)
        loader = self._loaders.get(file_type)
        if loader is None:
            raise UnsupportedFileTypeError(f"No loader is configured for {file_type.value} files.")

        items = loader.load(source)
        segments = self._resolve(items, loader)
        usage = reduce(lambda total, s: total + s.usage, segments, TokenUsage())
        logger.info(
            "Processed %s (%s): %d segment(s), %d input / %d output tokens",
            source.filename,
            file_type.value,
            len(segments),
            usage.input_tokens,
            usage.output_tokens,
        )
        return OcrResult(
            filename=source.filename,
            file_type=file_type,
            content_type=overall_content_type(segments),
            markdown=compose_markdown(segments),
            segments=tuple(segments),
            usage=usage,
        )

    def _resolve(self, items: list[WorkItem], loader: DocumentLoader) -> list[Segment]:
        def resolve(item: WorkItem) -> list[Segment]:
            if isinstance(item, Segment):
                return [item]
            return self._extract(item, loader)

        pool = ThreadPoolExecutor(max_workers=self._max_concurrency)
        try:
            groups = list(pool.map(resolve, items))
        finally:
            # On failure, don't start (and pay for) inputs that haven't been sent yet.
            pool.shutdown(wait=True, cancel_futures=True)
        return [segment for group in groups for segment in group]

    def _extract(self, visual: VisualInput, loader: DocumentLoader) -> list[Segment]:
        try:
            segment = self._vision_model.extract(visual)
        except OutputTruncatedError:
            parts = loader.split(visual)
            if not parts:
                logger.warning("Output for %s exceeded the token limit and cannot be split", visual.label)
                return [
                    Segment(
                        ContentType.UNPROCESSABLE,
                        "",
                        description=f"The content of {visual.label} is too long to extract in one model response.",
                        label=visual.label,
                        title=visual.title,
                        model=self._vision_model.model_id,
                    )
                ]
            logger.info("Output for %s was truncated; retrying as %d smaller parts", visual.label, len(parts))
            return [segment for part in parts for segment in self._extract(part, loader)]
        return [replace(segment, label=visual.label, title=visual.title)]
