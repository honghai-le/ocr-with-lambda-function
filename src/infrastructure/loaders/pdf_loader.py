from __future__ import annotations

from io import BytesIO

from pypdf import PdfReader, PdfWriter

from application.ports import WorkItem
from domain.errors import DocumentReadError, DocumentTooLargeError
from domain.models import ContentType, FileType, Segment, SourceFile, VisualInput, VisualKind
from domain.routing import ContentKind, DocumentPlan, PlanUnit, Route

PDF_MEDIA_TYPE = "application/pdf"
NO_PAGES = Segment(ContentType.UNPROCESSABLE, "", description="The PDF has no pages.", label="pdf")


class PdfLoader:
    """Send PDFs (text or scanned) to the vision model in page chunks.

    Claude reads PDFs natively, so pages are never rasterised here. Chunks keep each
    response well under the output token limit and each request under the API's
    request size limit.
    """

    def __init__(self, *, pages_per_chunk: int, max_chunk_bytes: int, max_pages: int) -> None:
        self._pages_per_chunk = max(1, pages_per_chunk)
        self._max_chunk_bytes = max_chunk_bytes
        self._max_pages = max_pages

    def load(self, source: SourceFile) -> list[WorkItem]:
        reader = self.open(source.data)
        total = len(reader.pages)
        if total == 0:
            return [NO_PAGES]

        fits_one_request = total <= self._pages_per_chunk and len(source.data) <= self._max_chunk_bytes
        if fits_one_request and not reader.is_encrypted:
            return [_visual(source.data, first_page=1, page_count=total)]

        return list(self.visuals_for_pages(reader, 0, total))

    def plan(self, source: SourceFile) -> DocumentPlan:
        total = len(self.open(source.data).pages)
        units = tuple(
            PlanUnit(f"page {n}", ContentKind.UNCLASSIFIED, Route.VISION, "content routing is off", page=n)
            for n in range(1, total + 1)
        )
        return DocumentPlan(source.filename, FileType.PDF, units)

    def open(self, data: bytes) -> PdfReader:
        """Open the PDF and enforce the page limit."""
        reader = open_pdf(data)
        total = len(reader.pages)
        if total > self._max_pages:
            raise DocumentTooLargeError(f"The PDF has {total} pages; the limit is {self._max_pages}.")
        return reader

    def visuals_for_pages(self, reader: PdfReader, start: int, end: int) -> list[VisualInput]:
        """Pages start..end-1 (0-based) as request-sized chunks of at most pages_per_chunk pages."""
        visuals: list[VisualInput] = []
        for chunk_start in range(start, end, self._pages_per_chunk):
            chunk_end = min(chunk_start + self._pages_per_chunk, end)
            visuals.extend(self._chunk(reader, chunk_start, chunk_end, first_page=chunk_start + 1))
        return visuals

    def split(self, visual: VisualInput) -> list[VisualInput]:
        if visual.page_count < 2:
            return []
        reader = open_pdf(visual.data)
        count = len(reader.pages)
        middle = count // 2
        return self._chunk(reader, 0, middle, visual.first_page) + self._chunk(
            reader, middle, count, visual.first_page + middle
        )

    def _chunk(self, reader: PdfReader, start: int, end: int, first_page: int) -> list[VisualInput]:
        data = _write(reader, start, end)
        count = end - start
        if len(data) <= self._max_chunk_bytes:
            return [_visual(data, first_page=first_page, page_count=count)]
        if count == 1:
            raise DocumentTooLargeError(
                f"Page {first_page} is larger than the {self._max_chunk_bytes}-byte request limit."
            )
        middle = start + count // 2
        return self._chunk(reader, start, middle, first_page) + self._chunk(
            reader, middle, end, first_page + (middle - start)
        )


def open_pdf(data: bytes) -> PdfReader:
    try:
        reader = PdfReader(BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            raise DocumentReadError("The PDF is password-protected.")
        len(reader.pages)  # force parsing so corrupt files fail here
        return reader
    except DocumentReadError:
        raise
    except Exception as exc:  # pypdf raises many exception types for malformed files
        raise DocumentReadError(f"The PDF could not be read: {exc}") from exc


def _write(reader: PdfReader, start: int, end: int) -> bytes:
    writer = PdfWriter()
    for index in range(start, end):
        writer.add_page(reader.pages[index])
    buffer = BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def _visual(data: bytes, *, first_page: int, page_count: int) -> VisualInput:
    last_page = first_page + page_count - 1
    label = f"page {first_page}" if page_count == 1 else f"pages {first_page}-{last_page}"
    return VisualInput(
        VisualKind.PDF,
        PDF_MEDIA_TYPE,
        data,
        label=label,
        first_page=first_page,
        page_count=page_count,
    )
