"""PDF loader with content routing: each page goes to the cheapest reader that can handle it.

1. Profile every page from its objects (pdf_profiler). No rendering, no model.
2. Classify each page with the rules in domain.routing.
3. Route it:
   - skip           blank pages
   - local          born-digital text, read from the text layer; born-digital tables
                    rebuilt as Markdown tables and text columns read column by column,
                    both from word positions (domain.layout)
   - local+figures  the same, plus each figure cropped and sent to Claude
                    (Azure AI Search does the same: native text, plus OCR of the images only)
   - vision         scans, charts, diagrams and layouts the code cannot split reliably go
                    to Claude, consecutive pages in one request so it keeps cross-page context

If PDFium cannot read a file that pypdf can, every page goes to Claude as before.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Iterator

from pypdfium2 import PdfiumError

from application.ports import WorkItem
from domain.composition import markdown_table
from domain.errors import DocumentReadError
from domain.layout import Layout, column_texts, stream_text
from domain.models import ContentType, FileType, Segment, SourceFile, VisualInput, VisualKind
from domain.routing import (
    Box,
    ContentKind,
    DocumentPlan,
    PageProfile,
    PlacedImage,
    PlanUnit,
    Route,
    RoutingThresholds,
    classify_grid,
    decide_page,
)
from infrastructure.loaders.image_normalizer import ImageNormalizer
from infrastructure.loaders.pdf_loader import NO_PAGES, PdfLoader
from infrastructure.loaders.pdf_profiler import ProfiledPdf, render_scale

logger = logging.getLogger(__name__)

ALL_BLANK = Segment(ContentType.UNPROCESSABLE, "", description="Every page of the PDF is blank.", label="pdf")


class RoutedPdfLoader:
    def __init__(
        self,
        pages: PdfLoader,
        normalizer: ImageNormalizer,
        *,
        thresholds: RoutingThresholds = RoutingThresholds(),
    ) -> None:
        self._pages = pages
        self._normalizer = normalizer
        self._thresholds = thresholds

    def plan(self, source: SourceFile) -> DocumentPlan:
        reader = self._pages.open(source.data)
        try:
            with ProfiledPdf(source.data) as pdf:
                units = tuple(self._decide(pdf, i)[1] for i in range(len(reader.pages)))
        except (DocumentReadError, PdfiumError) as exc:
            logger.warning("Content routing skipped for %s: %s", source.filename, exc)
            return self._pages.plan(source)
        return DocumentPlan(source.filename, FileType.PDF, units)

    def load(self, source: SourceFile) -> list[WorkItem]:
        reader = self._pages.open(source.data)
        total = len(reader.pages)
        if total == 0:
            return [NO_PAGES]
        try:
            with ProfiledPdf(source.data) as pdf:
                decisions = [self._decide(pdf, i) for i in range(total)]
                units = [unit for _, unit in decisions]
                if all(unit.route is Route.VISION for unit in units):
                    items = self._pages.load(source)  # nothing to save: the file as before
                else:
                    items = self._items(pdf, reader, decisions)
        except (DocumentReadError, PdfiumError) as exc:
            logger.warning("Content routing skipped for %s: %s", source.filename, exc)
            return self._pages.load(source)

        counts = Counter(unit.route.value for unit in units)
        logger.info("Routed %s: %s", source.filename, ", ".join(f"{n} {r}" for r, n in sorted(counts.items())))
        return items or [ALL_BLANK]

    def split(self, visual: VisualInput) -> list[VisualInput]:
        return self._pages.split(visual) if visual.kind is VisualKind.PDF else []

    def _decide(self, pdf: ProfiledPdf, index: int) -> tuple[PageProfile, PlanUnit]:
        profile = pdf.profile(index)
        return profile, decide_page(profile, self._thresholds)

    def _items(self, pdf: ProfiledPdf, reader, decisions: list[tuple[PageProfile, PlanUnit]]) -> list[WorkItem]:
        items: list[WorkItem] = []
        run_start: int | None = None  # first page (0-based) of the pending run of vision pages
        for index, (profile, unit) in enumerate(decisions):
            if unit.route is Route.VISION:
                run_start = index if run_start is None else run_start
                continue
            if run_start is not None:
                items.extend(self._pages.visuals_for_pages(reader, run_start, index))
                run_start = None
            if unit.route is Route.SKIP:
                continue
            layout = pdf.layout(index)
            if layout is not None:
                items.extend(layout_segments(layout, unit.label, self._thresholds))
            elif text := pdf.text(index):
                items.append(Segment(ContentType.TEXT, text, label=unit.label))
            if unit.route is Route.LOCAL_WITH_FIGURES:
                items.extend(self._figures(pdf, index, profile, unit))
        if run_start is not None:
            items.extend(self._pages.visuals_for_pages(reader, run_start, len(decisions)))
        return items

    def _figures(self, pdf: ProfiledPdf, index: int, profile: PageProfile, unit: PlanUnit) -> Iterator[VisualInput]:
        for number, box in enumerate(unit.figures, start=1):
            png = pdf.render_region(index, box, scale=render_scale(_largest_image_in(box, profile.images), box))
            for frame in self._normalizer.normalize(png):
                yield VisualInput(
                    VisualKind.IMAGE,
                    frame.media_type,
                    frame.data,
                    label=f"{unit.label}, figure {number}",
                )


def layout_segments(layout: Layout, label: str, thresholds: RoutingThresholds = RoutingThresholds()) -> list[Segment]:
    """A page with tables or text columns, top to bottom: the text between grids in
    content-stream order, each table as a Markdown table, each set of columns column by
    column."""
    segments: list[Segment] = []

    def add_text(text: str) -> None:
        if text.strip():
            segments.append(Segment(ContentType.TEXT, text.strip(), label=label))

    start = tables = 0
    for grid in layout.grids:
        add_text(stream_text(layout.lines[start : grid.first_line]))
        if classify_grid(grid, thresholds) is ContentKind.COLUMNS:
            add_text("\n\n".join(column_texts(grid)))
        else:
            tables += 1
            segments.append(Segment(ContentType.TABLE, markdown_table(grid.rows), label=f"{label}, table {tables}"))
        start = grid.last_line + 1
    add_text(stream_text(layout.lines[start:]))
    return segments


def _largest_image_in(box: Box, images: tuple[PlacedImage, ...]) -> PlacedImage | None:
    def overlap(image: PlacedImage) -> float:
        b = image.box
        width = min(box[2], b[2]) - max(box[0], b[0])
        height = min(box[3], b[3]) - max(box[1], b[1])
        return max(0.0, width) * max(0.0, height)

    best = max(images, key=overlap, default=None)
    return best if best is not None and overlap(best) > 0 else None
