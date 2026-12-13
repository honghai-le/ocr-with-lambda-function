"""Spreadsheets are already structured, so they are read locally, without the LLM:

- cells become Markdown tables
- charts become a data table (or a Chart.js config) read from the chart's own XML
- shapes joined by connectors become a Mermaid flowchart, read from the drawing XML
- SmartArt becomes a Mermaid hierarchy, read from its data part

Only pictures, which hold nothing but pixels, are sent to the vision model.
"""

from __future__ import annotations

import csv
import io
import logging
import zipfile
from dataclasses import dataclass, field

from openpyxl import load_workbook

from application.ports import WorkItem
from domain.composition import markdown_table
from domain.errors import DocumentReadError, DocumentTooLargeError
from domain.figures import ChartFormat, describe_chart, describe_diagram, render_chart, render_mermaid
from domain.models import ContentType, FileType, Segment, SourceFile, VisualInput, VisualKind
from domain.routing import ContentKind, DocumentPlan, PlanUnit, Route
from infrastructure.loaders.image_normalizer import ImageNormalizer
from infrastructure.loaders.xlsx_drawings import SheetDrawing, make_range_resolver, read_sheet_drawings

logger = logging.getLogger(__name__)

_MEDIA_PREFIX = "xl/media/"
_EMPTY_WORKBOOK = Segment(ContentType.UNPROCESSABLE, "", description="The workbook contains no data.", label="workbook")


@dataclass
class _Sheet:
    title: str
    rows: list[tuple] = field(default_factory=list)
    drawing: SheetDrawing | None = None


class XlsxLoader:
    def __init__(
        self,
        normalizer: ImageNormalizer,
        *,
        max_images: int,
        chart_format: ChartFormat = ChartFormat.TABLE,
    ) -> None:
        self._normalizer = normalizer
        self._max_images = max_images
        self._chart_format = chart_format

    def load(self, source: SourceFile) -> list[WorkItem]:
        items, _ = self._walk(source.data, read_pictures=True)
        return items or [_EMPTY_WORKBOOK]

    def plan(self, source: SourceFile) -> DocumentPlan:
        _, units = self._walk(source.data, read_pictures=False)
        return DocumentPlan(source.filename, FileType.SPREADSHEET, tuple(units))

    def split(self, visual: VisualInput) -> list[VisualInput]:
        return []

    def _walk(self, data: bytes, *, read_pictures: bool) -> tuple[list[WorkItem], list[PlanUnit]]:
        """Every part of the workbook, sheet by sheet: what to emit, and how it is routed."""
        sheets = self._read_cells(data)
        items: list[WorkItem] = []
        units: list[PlanUnit] = []
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            media = sorted(n for n in archive.namelist() if n.startswith(_MEDIA_PREFIX))
            if len(media) > self._max_images:
                raise DocumentTooLargeError(
                    f"The workbook has {len(media)} embedded images; the limit is {self._max_images}."
                )
            sheets = self._attach_drawings(archive, sheets)
            placed: set[str] = set()

            for sheet in sheets:
                where = f"sheet '{sheet.title}'"
                table = markdown_table(sheet.rows)
                if table:
                    items.append(Segment(ContentType.TABLE, table, label=where, title=f"Sheet: {sheet.title}"))
                    units.append(PlanUnit(where, ContentKind.TABLE, Route.LOCAL, f"{len(sheet.rows)} rows read from the cells"))
                drawing = sheet.drawing
                if drawing is None:
                    continue

                for number, chart in enumerate(drawing.charts, start=1):
                    name = chart.title or f"Chart {number}"
                    label = f"{where} chart {number}"
                    items.append(
                        Segment(
                            ContentType.DIAGRAM,
                            render_chart(chart, self._chart_format),
                            description=describe_chart(chart),
                            label=label,
                            title=f"Chart: {name} ({sheet.title})",
                        )
                    )
                    units.append(
                        PlanUnit(label, ContentKind.CHART, Route.LOCAL, f"{chart.chart_type} chart, {len(chart.series)} series read from the chart XML")
                    )

                for number, diagram in enumerate(drawing.diagrams, start=1):
                    label = f"{where} diagram {number}"
                    items.append(
                        Segment(
                            ContentType.DIAGRAM,
                            render_mermaid(diagram),
                            description=describe_diagram(diagram),
                            label=label,
                            title=f"Diagram {number} ({sheet.title})",
                        )
                    )
                    units.append(
                        PlanUnit(
                            label,
                            ContentKind.DIAGRAM,
                            Route.LOCAL,
                            f"{len(diagram.nodes)} shapes and {len(diagram.edges)} connections read from the "
                            f"{'SmartArt data' if diagram.kind == 'smartart' else 'drawing XML'}",
                        )
                    )

                if drawing.shape_texts:
                    label = f"{where} text boxes"
                    items.append(
                        Segment(ContentType.TEXT, "\n\n".join(drawing.shape_texts), label=label, title=f"Text boxes ({sheet.title})")
                    )
                    units.append(PlanUnit(label, ContentKind.TEXT, Route.LOCAL, f"{len(drawing.shape_texts)} shapes with text, not connected"))

                for picture in drawing.pictures:
                    if picture.media_path in placed:
                        continue
                    placed.add(picture.media_path)
                    short_name = picture.media_path.rsplit("/", 1)[-1]
                    label = f"{where} image {short_name}"
                    units.append(PlanUnit(label, ContentKind.PICTURE, Route.VISION, "a picture holds only pixels"))
                    if read_pictures:
                        items.extend(self._picture(archive, picture.media_path, label, f"Image on {sheet.title}: {short_name}"))

                for what in drawing.unsupported:
                    units.append(PlanUnit(f"{where} graphic", ContentKind.DIAGRAM, Route.SKIP, f"{what}: not read yet"))
                    logger.warning("Sheet %s has %s, which is not read yet", sheet.title, what)

            for name in media:
                if name in placed:
                    continue
                short_name = name[len(_MEDIA_PREFIX):]
                label = f"embedded image {short_name}"
                units.append(PlanUnit(label, ContentKind.PICTURE, Route.VISION, "a picture holds only pixels"))
                if read_pictures:
                    items.extend(self._picture(archive, name, label, f"Embedded image: {short_name}"))
        return items, units

    def _read_cells(self, data: bytes) -> list[_Sheet]:
        try:
            workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        except Exception as exc:  # openpyxl raises several types for corrupt files
            raise DocumentReadError(f"The workbook could not be read: {exc}") from exc
        try:
            return [_Sheet(sheet.title, list(sheet.iter_rows(values_only=True))) for sheet in workbook.worksheets]
        finally:
            workbook.close()

    def _attach_drawings(self, archive: zipfile.ZipFile, sheets: list[_Sheet]) -> list[_Sheet]:
        """Pair each sheet with its drawing, in workbook order (chartsheets included)."""
        by_title = {sheet.title: sheet for sheet in sheets}
        try:
            drawings = read_sheet_drawings(archive, make_range_resolver({s.title: s.rows for s in sheets}))
        except Exception as exc:  # a drawing must never cost us the cells
            logger.warning("Workbook drawings could not be read, using cells and images only: %s", exc)
            return sheets
        ordered = []
        for drawing in drawings:
            sheet = by_title.pop(drawing.sheet_title, None) or _Sheet(drawing.sheet_title)
            sheet.drawing = drawing
            ordered.append(sheet)
        return ordered + list(by_title.values())

    def _picture(self, archive: zipfile.ZipFile, name: str, label: str, title: str) -> list[VisualInput]:
        try:
            frames = self._normalizer.normalize(archive.read(name))
        except (DocumentReadError, KeyError):
            # e.g. EMF/WMF vector images, which Pillow cannot render on Linux.
            logger.warning("Skipping embedded image %s: format not supported", name)
            return []
        return [VisualInput(VisualKind.IMAGE, frame.media_type, frame.data, label=label, title=title) for frame in frames]


class CsvLoader:
    def load(self, source: SourceFile) -> list[WorkItem]:
        text = _decode(source.data)
        try:
            dialect: type[csv.Dialect] | csv.Dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|")
        except csv.Error:
            dialect = csv.excel
        try:
            table = markdown_table(csv.reader(io.StringIO(text), dialect))
        except csv.Error as exc:
            raise DocumentReadError(f"The CSV file could not be parsed: {exc}") from exc
        if not table:
            return [
                Segment(ContentType.UNPROCESSABLE, "", description="The CSV file contains no data.", label="csv")
            ]
        return [Segment(ContentType.TABLE, table, label="csv")]

    def plan(self, source: SourceFile) -> DocumentPlan:
        unit = PlanUnit("csv", ContentKind.TABLE, Route.LOCAL, "rows read from the file")
        return DocumentPlan(source.filename, FileType.CSV, (unit,))

    def split(self, visual: VisualInput) -> list[VisualInput]:
        return []


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("latin-1")
