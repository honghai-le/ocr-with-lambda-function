"""Measure what each PDF page is made of, from its objects, with PDFium (pypdfium2).

No rendering and no model: text characters, placed pictures and drawn paths come from
the page's content stream. Rendering is used only to crop a figure for Claude.

PDFium is not thread-safe: use one ProfiledPdf from one thread at a time.
"""

from __future__ import annotations

import io
import re

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c

from domain.errors import DocumentReadError
from domain.routing import Box, PageProfile, PlacedImage, count_garbage, count_tabular_lines

# Paths covering this share of the page are backgrounds or page borders, not graphics.
_BACKGROUND_SHARE = 0.9
# A path thinner than this (points) in either direction is a rule or an underline, not a shape.
_MIN_SHAPE_SIDE = 2.0
_NON_SPACE = re.compile(r"\S")


class ProfiledPdf:
    def __init__(self, data: bytes) -> None:
        try:
            self._document = pdfium.PdfDocument(data)
        except pdfium.PdfiumError as exc:
            raise DocumentReadError(f"The PDF could not be read: {exc}") from exc

    def __enter__(self) -> ProfiledPdf:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        self._document.close()

    def __len__(self) -> int:
        return len(self._document)

    def profile(self, index: int) -> PageProfile:
        page = self._document[index]
        textpage = page.get_textpage()
        try:
            page_box = tuple(page.get_cropbox())
            page_area = max(1.0, (page_box[2] - page_box[0]) * (page_box[3] - page_box[1]))

            invisible = 0
            images: list[PlacedImage] = []
            paths = 0
            shapes: list = []
            for obj in page.get_objects(textpage=textpage):
                if obj.type == pdfium_c.FPDF_PAGEOBJ_TEXT:
                    if pdfium_c.FPDFTextObj_GetTextRenderMode(obj.raw) == pdfium_c.FPDF_TEXTRENDERMODE_INVISIBLE:
                        invisible += len(_NON_SPACE.findall(obj.extract()))
                elif obj.type == pdfium_c.FPDF_PAGEOBJ_IMAGE:
                    width, height = obj.get_px_size()
                    images.append(PlacedImage(_box(obj.get_bounds()), width, height))
                elif obj.type in (pdfium_c.FPDF_PAGEOBJ_PATH, pdfium_c.FPDF_PAGEOBJ_SHADING):
                    left, bottom, right, top = obj.get_bounds()
                    if (right - left) * (top - bottom) < _BACKGROUND_SHARE * page_area:
                        paths += 1
                        if right - left > _MIN_SHAPE_SIDE and top - bottom > _MIN_SHAPE_SIDE:
                            shapes.append(_box((left, bottom, right, top)))

            text = textpage.get_text_range()
            all_chars = len(_NON_SPACE.findall(text))
            text_boxes = [_box(textpage.get_rect(i)) for i in range(textpage.count_rects())]
            return PageProfile(
                page_number=index + 1,
                page_box=_box(page_box),
                text_chars=max(0, all_chars - invisible),
                invisible_text_chars=invisible,
                garbage_chars=count_garbage(text),
                tabular_lines=count_tabular_lines(text_boxes),
                images=tuple(images),
                vector_paths=paths,
                shape_boxes=tuple(shapes),
                rotation=page.get_rotation(),
            )
        finally:
            textpage.close()
            page.close()

    def text(self, index: int) -> str:
        """The page's text layer as Markdown paragraphs, in content-stream order."""
        page = self._document[index]
        textpage = page.get_textpage()
        try:
            return text_to_markdown(textpage.get_text_range())
        finally:
            textpage.close()
            page.close()

    def render_region(self, index: int, box: Box, *, scale: float) -> bytes:
        """Render one region of a page as PNG: a figure exactly as a reader sees it."""
        page = self._document[index]
        try:
            left, bottom, right, top = page.get_cropbox()
            crop = (
                max(0.0, box[0] - left),
                max(0.0, box[1] - bottom),
                max(0.0, right - box[2]),
                max(0.0, top - box[3]),
            )
            bitmap = page.render(scale=scale, crop=crop)
            buffer = io.BytesIO()
            bitmap.to_pil().save(buffer, format="PNG")
            return buffer.getvalue()
        finally:
            page.close()


def render_scale(image: PlacedImage | None, box: Box, *, minimum: float = 2.0, maximum: float = 4.0) -> float:
    """Render a figure near its own resolution: at least 144 dpi, at most 288 dpi."""
    width = box[2] - box[0]
    if image is None or width <= 0 or image.pixel_width <= 0:
        return minimum
    return min(maximum, max(minimum, image.pixel_width / width))


def text_to_markdown(text: str) -> str:
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    markdown = "\n".join(lines).strip()
    return re.sub(r"\n{3,}", "\n\n", markdown)


def _box(values) -> Box:
    left, bottom, right, top = (float(v) for v in values)
    return (left, bottom, right, top)
