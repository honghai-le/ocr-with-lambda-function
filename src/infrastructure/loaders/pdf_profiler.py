"""Measure what each PDF page is made of, from its objects, with PDFium (pypdfium2).

No rendering and no model: text characters, placed pictures and drawn paths come from
the page's content stream. Rendering is used only to crop a figure for Claude.

When a page may hold a table or columns (text with column-sized gaps, or drawn lines),
its characters are assembled into words and its straight path segments into ruling
lines, and domain.layout reads the grid from where they sit.

PDFium is not thread-safe: use one ProfiledPdf from one thread at a time.
"""

from __future__ import annotations

import ctypes
import io
import re

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c

from domain.errors import DocumentReadError
from domain.layout import Layout, Rule, Word, read_layout
from domain.routing import Box, PageProfile, PlacedImage, count_garbage, count_tabular_lines

# Paths covering this share of the page are backgrounds or page borders, not graphics.
_BACKGROUND_SHARE = 0.9
# A path thinner than this (points) in either direction is a rule or an underline, not a shape.
_MIN_SHAPE_SIDE = 2.0
_NON_SPACE = re.compile(r"\S")
# Layout reading is skipped on pages beyond these sizes: they go by the coarser line count.
_MAX_LAYOUT_CHARS = 20_000
_MAX_RULE_PATHS = 5_000
_MAX_PATH_SEGMENTS = 500
# A straight segment this short (points) is a tick or an arrow head, not a ruling line.
_MIN_RULE_LENGTH = 3.0
# Drawn paths within this distance (points) of a grid's box belong to the table.
_GRID_MARGIN = 2.0
_IDENTITY = pdfium.PdfMatrix()


class ProfiledPdf:
    def __init__(self, data: bytes) -> None:
        try:
            self._document = pdfium.PdfDocument(data)
        except pdfium.PdfiumError as exc:
            raise DocumentReadError(f"The PDF could not be read: {exc}") from exc
        self._layouts: dict[int, Layout] = {}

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
            rotation = page.get_rotation()

            invisible = 0
            images: list[PlacedImage] = []
            path_boxes: list[Box] = []
            rules: list[Rule] = []
            path_objects = []
            to_page = {0: _IDENTITY}  # nesting level -> matrix from that level's space to the page
            for obj in page.get_objects(textpage=textpage):
                matrix = to_page[obj.level]
                if obj.type == pdfium_c.FPDF_PAGEOBJ_FORM:
                    to_page[obj.level + 1] = obj.get_matrix().multiply(matrix)
                elif obj.type == pdfium_c.FPDF_PAGEOBJ_TEXT:
                    if pdfium_c.FPDFTextObj_GetTextRenderMode(obj.raw) == pdfium_c.FPDF_TEXTRENDERMODE_INVISIBLE:
                        invisible += len(_NON_SPACE.findall(obj.extract()))
                elif obj.type == pdfium_c.FPDF_PAGEOBJ_IMAGE:
                    width, height = obj.get_px_size()
                    images.append(PlacedImage(_bounds(obj, matrix), width, height))
                elif obj.type in (pdfium_c.FPDF_PAGEOBJ_PATH, pdfium_c.FPDF_PAGEOBJ_SHADING):
                    left, bottom, right, top = _bounds(obj, matrix)
                    if (right - left) * (top - bottom) < _BACKGROUND_SHARE * page_area:
                        path_boxes.append((left, bottom, right, top))
                        if obj.type == pdfium_c.FPDF_PAGEOBJ_PATH:
                            path_objects.append((obj, matrix))

            text = textpage.get_text_range()
            all_chars = len(_NON_SPACE.findall(text))
            text_boxes = [_box(textpage.get_rect(i)) for i in range(textpage.count_rects())]
            tabular_lines = count_tabular_lines(text_boxes)

            # Read tables and columns only where they can be: an upright page with visible
            # text that has column-sized gaps or drawn lines. Everything else keeps the
            # coarse line count, which sends any layout in columns to Claude.
            layout = None
            if (
                rotation % 360 == 0
                and invisible == 0
                and 0 < textpage.count_chars() <= _MAX_LAYOUT_CHARS
                and (tabular_lines or len(path_objects) >= 3)
            ):
                if len(path_objects) <= _MAX_RULE_PATHS:
                    for obj, matrix in path_objects:
                        rules.extend(_rules(obj, matrix))
                layout = read_layout(_words(textpage), rules)
                tabular_lines = layout.tabular_lines
                if layout.grids:
                    self._layouts[index] = layout

            grid_boxes = [_grow(grid.box, _GRID_MARGIN) for grid in layout.grids] if layout else []
            outside = [box for box in path_boxes if not any(_inside(box, grid) for grid in grid_boxes)]
            shapes = [box for box in outside if box[2] - box[0] > _MIN_SHAPE_SIDE and box[3] - box[1] > _MIN_SHAPE_SIDE]
            return PageProfile(
                page_number=index + 1,
                page_box=_box(page_box),
                text_chars=max(0, all_chars - invisible),
                invisible_text_chars=invisible,
                garbage_chars=count_garbage(text),
                tabular_lines=tabular_lines,
                images=tuple(images),
                vector_paths=len(outside),
                shape_boxes=tuple(shapes),
                rotation=rotation,
                grids=layout.grids if layout else (),
                table_paths=len(path_boxes) - len(outside),
            )
        finally:
            textpage.close()
            page.close()

    def layout(self, index: int) -> Layout | None:
        """The tables and columns found on a page by profile(index), or None if it has none."""
        return self._layouts.get(index)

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


def _bounds(obj, matrix: pdfium.PdfMatrix) -> Box:
    """An object's bounds on the page. Objects inside a form report them in the form's space."""
    if obj.level == 0:
        return _box(obj.get_bounds())
    return _box(matrix.on_rect(*obj.get_bounds()))


def _words(textpage) -> list[Word]:
    """The page's characters joined into words: split at spaces (PDFium adds one where it
    sees a word gap), at line breaks, and where the next character does not follow on."""
    words: list[Word] = []
    text: list[str] = []
    box: list[float] = []
    first = 0  # index of the word's first character: its place in the content stream

    def flush() -> None:
        if text:
            words.append(Word("".join(text), (box[0], box[1], box[2], box[3]), first))
            text.clear()

    for i in range(textpage.count_chars()):
        code = pdfium_c.FPDFText_GetUnicode(textpage.raw, i)
        char = chr(code) if 0 < code < 0x110000 else ""
        if not char or char.isspace():
            flush()
            continue
        left, bottom, right, top = textpage.get_charbox(i, loose=True)
        if right <= left or top <= bottom:
            continue
        if text:
            height = min(box[3] - box[1], top - bottom)
            if (
                left < box[2] - height  # goes back: a new line or a new text run
                or left - box[2] > 0.3 * height
                or abs((box[1] + box[3]) / 2 - (bottom + top) / 2) > 0.5 * height
            ):
                flush()
        if text:
            box[:] = [min(box[0], left), min(box[1], bottom), max(box[2], right), max(box[3], top)]
        else:
            box[:] = [left, bottom, right, top]
            first = i
        text.append(char)
    flush()
    return words


def _rules(obj, to_page: pdfium.PdfMatrix) -> list[Rule]:
    """The horizontal and vertical straight segments of a drawn path, on the page."""
    count = pdfium_c.FPDFPath_CountSegments(obj.raw)
    if count <= 0 or count > _MAX_PATH_SEGMENTS:
        return []
    matrix = obj.get_matrix().multiply(to_page)
    rules: list[Rule] = []

    def add(a: tuple[float, float], b: tuple[float, float]) -> None:
        dx, dy = abs(a[0] - b[0]), abs(a[1] - b[1])
        if dy <= 1.0 and dx >= _MIN_RULE_LENGTH:
            rules.append(Rule(True, (a[1] + b[1]) / 2, min(a[0], b[0]), max(a[0], b[0])))
        elif dx <= 1.0 and dy >= _MIN_RULE_LENGTH:
            rules.append(Rule(False, (a[0] + b[0]) / 2, min(a[1], b[1]), max(a[1], b[1])))

    x, y = ctypes.c_float(), ctypes.c_float()
    start = previous = None
    for k in range(count):
        segment = pdfium_c.FPDFPath_GetPathSegment(obj.raw, k)
        if not segment or not pdfium_c.FPDFPathSegment_GetPoint(segment, ctypes.byref(x), ctypes.byref(y)):
            return rules
        point = matrix.on_point(x.value, y.value)
        kind = pdfium_c.FPDFPathSegment_GetType(segment)
        if kind == pdfium_c.FPDF_SEGMENT_MOVETO:
            start = point
        elif kind == pdfium_c.FPDF_SEGMENT_LINETO and previous is not None:
            add(previous, point)
        previous = point
        if pdfium_c.FPDFPathSegment_GetClose(segment) and start is not None:
            add(point, start)
            previous = start
    return rules


def _grow(box: Box, margin: float) -> Box:
    return (box[0] - margin, box[1] - margin, box[2] + margin, box[3] + margin)


def _inside(box: Box, outer: Box) -> bool:
    return box[0] >= outer[0] and box[1] >= outer[1] and box[2] <= outer[2] and box[3] <= outer[3]
