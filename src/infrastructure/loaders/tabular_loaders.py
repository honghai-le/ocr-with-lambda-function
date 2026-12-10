"""Spreadsheets are already structured: their cells become Markdown tables locally, without
the LLM. Only pictures embedded in a workbook are sent to the vision model."""

from __future__ import annotations

import csv
import io
import logging
import zipfile

from openpyxl import load_workbook

from application.ports import WorkItem
from domain.composition import markdown_table
from domain.errors import DocumentReadError, DocumentTooLargeError
from domain.models import ContentType, Segment, SourceFile, VisualInput, VisualKind
from infrastructure.loaders.image_normalizer import ImageNormalizer

logger = logging.getLogger(__name__)

_MEDIA_PREFIX = "xl/media/"


class XlsxLoader:
    def __init__(self, normalizer: ImageNormalizer, *, max_images: int) -> None:
        self._normalizer = normalizer
        self._max_images = max_images

    def load(self, source: SourceFile) -> list[WorkItem]:
        items: list[WorkItem] = [*self._sheets(source.data), *self._embedded_images(source.data)]
        if not items:
            return [
                Segment(
                    ContentType.UNPROCESSABLE,
                    "",
                    description="The workbook contains no data.",
                    label="workbook",
                )
            ]
        return items

    def split(self, visual: VisualInput) -> list[VisualInput]:
        return []

    def _sheets(self, data: bytes) -> list[Segment]:
        try:
            workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        except Exception as exc:  # openpyxl raises several types for corrupt files
            raise DocumentReadError(f"The workbook could not be read: {exc}") from exc
        try:
            segments = []
            for sheet in workbook.worksheets:
                table = markdown_table(sheet.iter_rows(values_only=True))
                if table:
                    segments.append(
                        Segment(
                            ContentType.TABLE,
                            table,
                            label=f"sheet '{sheet.title}'",
                            title=f"Sheet: {sheet.title}",
                        )
                    )
            return segments
        finally:
            workbook.close()

    def _embedded_images(self, data: bytes) -> list[VisualInput]:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = sorted(n for n in archive.namelist() if n.startswith(_MEDIA_PREFIX))
            if len(names) > self._max_images:
                raise DocumentTooLargeError(
                    f"The workbook has {len(names)} embedded images; the limit is {self._max_images}."
                )
            visuals = []
            for name in names:
                short_name = name[len(_MEDIA_PREFIX):]
                try:
                    frames = self._normalizer.normalize(archive.read(name))
                except DocumentReadError:
                    # e.g. EMF/WMF vector images, which Pillow cannot render on Linux.
                    logger.warning("Skipping embedded image %s: format not supported", short_name)
                    continue
                visuals.extend(
                    VisualInput(
                        VisualKind.IMAGE,
                        frame.media_type,
                        frame.data,
                        label=f"embedded image {short_name}",
                        title=f"Embedded image: {short_name}",
                    )
                    for frame in frames
                )
            return visuals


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

    def split(self, visual: VisualInput) -> list[VisualInput]:
        return []


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("latin-1")
