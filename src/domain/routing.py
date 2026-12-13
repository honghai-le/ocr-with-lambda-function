"""Content routing: decide, from cheap structural features, how each part of a file is read.

Same shape as Microsoft's document services (layout first, then classify, then send each
part to the reader that fits it), but the first pass costs nothing: the features come
from the file's own structure (PDF page objects, XLSX parts), not from a model.
See src/README.md.

Pure rules. Infrastructure measures the features (PageProfile); this module decides.
"""

from __future__ import annotations

import math
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from enum import Enum

from domain.layout import Grid
from domain.models import FileType

Box = tuple[float, float, float, float]  # left, bottom, right, top (PDF points)


class ContentKind(str, Enum):
    # PDF pages
    BLANK = "blank"  # no text, no figure, no drawing
    TEXT = "text"  # born-digital text and nothing that needs a model
    TEXT_WITH_IMAGES = "text_with_images"  # born-digital text plus raster figures
    TABLE = "table"  # born-digital table: cells read from word positions (also a sheet's cells)
    COLUMNS = "columns"  # born-digital text in two to four columns, read column by column
    TABLE_LAYOUT = "table_layout"  # text in columns that the code cannot split reliably
    GRAPHICS = "graphics"  # vector drawing: chart, diagram, text drawn as outlines
    SCANNED = "scanned"  # a picture of a page, with or without an invisible OCR layer
    IMAGE_LAYOUT = "image_layout"  # large pictures mixed with real text: slides, posters, brochures
    UNREADABLE_TEXT = "unreadable_text"  # a text layer that does not decode to real characters
    UNCLASSIFIED = "unclassified"  # routing is off: every page goes to Claude as before
    # Spreadsheet parts and single images
    CHART = "chart"
    DIAGRAM = "diagram"
    PICTURE = "picture"


class Route(str, Enum):
    SKIP = "skip"  # nothing to read
    LOCAL = "local"  # read from the file itself, no model
    LOCAL_WITH_FIGURES = "local+figures"  # text read locally; each figure cropped and sent to Claude
    VISION = "vision"  # the whole unit is sent to Claude


@dataclass(frozen=True)
class PlacedImage:
    box: Box
    pixel_width: int = 0
    pixel_height: int = 0


@dataclass(frozen=True)
class PageProfile:
    """What a PDF page is made of, measured from its objects without rendering or a model."""

    page_number: int
    page_box: Box
    text_chars: int = 0  # visible, non-whitespace characters in the text layer
    invisible_text_chars: int = 0  # characters drawn invisibly (render mode 3): a scanner's OCR layer
    garbage_chars: int = 0  # characters that do not decode to real text
    tabular_lines: int = 0  # text lines split into columns that belong to no grid
    images: tuple[PlacedImage, ...] = ()
    vector_paths: int = 0  # drawn paths and shadings outside grids, page-sized backgrounds excluded
    shape_boxes: tuple[Box, ...] = ()  # drawn paths with an area (bars, boxes) outside grids
    rotation: int = 0
    grids: tuple[Grid, ...] = ()  # tables and text columns found from word positions
    table_paths: int = 0  # drawn paths inside grids: borders, rules and cell shading

    @property
    def page_area(self) -> float:
        return _area(self.page_box)

    @property
    def image_coverage(self) -> float:
        return coverage_ratio([image.box for image in self.images], self.page_box)

    @property
    def shape_coverage(self) -> float:
        return coverage_ratio(self.shape_boxes, self.page_box)

    @property
    def garbage_ratio(self) -> float:
        total = self.text_chars + self.invisible_text_chars
        return self.garbage_chars / total if total else 0.0


@dataclass(frozen=True)
class RoutingThresholds:
    """Starting values. Calibrate them on a labelled sample of your own documents."""

    # Below this many visible characters a page has no real text layer.
    min_text_chars: int = 20
    # Pictures covering at least this share of the page make it a scan (or an image-led layout).
    scanned_image_coverage: float = 0.6
    # Share of undecodable characters above which the text layer is not trusted.
    max_garbage_ratio: float = 0.1
    # Drawn paths at or above this count mean the page carries a chart, diagram or ruled table.
    min_graphic_paths: int = 25
    # Or a few drawn shapes with an area (bars, boxes) covering this share of the page:
    # a small chart drawn with few paths. A single banner or frame does not count.
    min_graphic_shapes: int = 3
    min_graphic_area: float = 0.02
    # Lines split into columns outside any grid, at or above this count, mean a layout the
    # code cannot read reliably.
    min_tabular_lines: int = 3
    # A grid is a table when at least this share of its cells hold text and one of its
    # columns holds short cells (labels, numbers).
    min_table_fill: float = 0.5
    max_short_cell_words: float = 3.0
    # A grid is text in columns when it is not ruled, has at most this many columns of
    # about the same width (widest / narrowest), every column holds prose (this many
    # words per line on average), and this share of its cells hold text.
    max_text_columns: int = 4
    max_column_width_ratio: float = 1.5
    min_column_words: float = 4.0
    min_column_fill: float = 0.7
    # Pictures smaller than this share of the page are decoration (logos, icons, bullets).
    min_figure_area: float = 0.02


@dataclass(frozen=True)
class PlanUnit:
    """One part of a file and how it will be read."""

    label: str  # "page 3", "sheet 'Sales'", "sheet 'Sales' chart 'Revenue'"
    kind: ContentKind
    route: Route
    reason: str
    page: int | None = None  # 1-based PDF page number
    figures: tuple[Box, ...] = field(default=(), compare=False)  # regions cropped for Claude


@dataclass(frozen=True)
class DocumentPlan:
    filename: str
    file_type: FileType
    units: tuple[PlanUnit, ...]

    def count(self, route: Route) -> int:
        return sum(1 for unit in self.units if unit.route is route)

    @property
    def vision_units(self) -> int:
        """Parts that reach Claude: whole units plus each cropped figure."""
        return sum(
            1 if unit.route is Route.VISION else len(unit.figures)
            for unit in self.units
            if unit.route in (Route.VISION, Route.LOCAL_WITH_FIGURES)
        )


def decide_page(profile: PageProfile, thresholds: RoutingThresholds = RoutingThresholds()) -> PlanUnit:
    """Classify one PDF page and choose its route.

    Misrouting is not symmetric: a scanned page sent to the local text reader loses its
    content silently, while a text page sent to Claude only costs money. Every rule
    that is unsure sends the page to Claude.
    """
    t = thresholds
    label = f"page {profile.page_number}"
    coverage = profile.image_coverage
    figures = figure_boxes(profile, t)

    def unit(kind: ContentKind, route: Route, reason: str, boxes: Sequence[Box] = ()) -> PlanUnit:
        return PlanUnit(label, kind, route, reason, page=profile.page_number, figures=tuple(boxes))

    graphics = _graphics_reason(profile, t)
    if profile.text_chars == 0 and profile.invisible_text_chars == 0 and not figures and graphics is None:
        return unit(ContentKind.BLANK, Route.SKIP, "no text, figure or drawing")

    if profile.garbage_ratio > t.max_garbage_ratio:
        return unit(
            ContentKind.UNREADABLE_TEXT,
            Route.VISION,
            f"{profile.garbage_ratio:.0%} of the text layer does not decode to real characters",
        )

    if coverage >= t.scanned_image_coverage:
        if profile.text_chars < t.min_text_chars:
            ocr_layer = " (has an invisible OCR layer)" if profile.invisible_text_chars else ""
            return unit(
                ContentKind.SCANNED,
                Route.VISION,
                f"pictures cover {coverage:.0%} of the page, {profile.text_chars} visible characters{ocr_layer}",
            )
        return unit(
            ContentKind.IMAGE_LAYOUT,
            Route.VISION,
            f"pictures cover {coverage:.0%} of the page around {profile.text_chars} characters of text",
        )

    if graphics is not None:
        return unit(ContentKind.GRAPHICS, Route.VISION, graphics)

    kinds = [classify_grid(grid, t) for grid in profile.grids]
    if None in kinds:
        unsure = sum(g.last_line - g.first_line + 1 for g, k in zip(profile.grids, kinds) if k is None)
        return unit(
            ContentKind.TABLE_LAYOUT,
            Route.VISION,
            f"{unsure} lines in columns that the code cannot split into reliable cells",
        )
    if profile.tabular_lines >= t.min_tabular_lines:
        return unit(
            ContentKind.TABLE_LAYOUT,
            Route.VISION,
            f"{profile.tabular_lines} lines split into columns outside any table",
        )

    kind, layout = _layout_kind(profile.grids, kinds)
    if figures:
        if profile.rotation % 360:
            return unit(
                ContentKind.TEXT_WITH_IMAGES,
                Route.VISION,
                f"{len(figures)} figure(s) on a rotated page, sent whole",
            )
        return unit(
            ContentKind.TEXT_WITH_IMAGES if kind is ContentKind.TEXT else kind,
            Route.LOCAL_WITH_FIGURES,
            f"{layout or f'{profile.text_chars} characters of text read locally'}, {len(figures)} figure(s) to Claude",
            figures,
        )

    if layout:
        return unit(kind, Route.LOCAL, layout)
    return unit(ContentKind.TEXT, Route.LOCAL, f"{profile.text_chars} characters of text, no figures")


def classify_grid(grid: Grid, thresholds: RoutingThresholds = RoutingThresholds()) -> ContentKind | None:
    """TABLE, COLUMNS, or None when the code cannot trust its own reading of the grid."""
    t = thresholds
    if grid.columns < 2 or grid.merged or grid.spanning:
        return None
    words, widths = grid.column_words, grid.column_widths
    if (
        not grid.ruled
        and grid.columns <= t.max_text_columns
        and max(widths) <= t.max_column_width_ratio * min(widths)
        and min(words) >= t.min_column_words
        and grid.fill_ratio >= t.min_column_fill
    ):
        return ContentKind.COLUMNS
    if grid.fill_ratio >= t.min_table_fill and min(words) <= t.max_short_cell_words:
        return ContentKind.TABLE
    return None


def _layout_kind(grids: Sequence[Grid], kinds: Sequence[ContentKind | None]) -> tuple[ContentKind, str]:
    tables = [g for g, k in zip(grids, kinds) if k is ContentKind.TABLE]
    columns = [g for g, k in zip(grids, kinds) if k is ContentKind.COLUMNS]
    parts = []
    if len(tables) == 1:
        table = tables[0]
        ruled = "ruled " if table.ruled else ""
        rows = sum(1 for row in table.rows if any(row))  # empty rows mark wider spacing only
        parts.append(f"{ruled}table of {rows} rows x {table.columns} columns read from word positions")
    elif tables:
        parts.append(f"{len(tables)} tables read from word positions")
    if columns:
        parts.append(f"text in {max(g.columns for g in columns)} columns read column by column")
    kind = ContentKind.TABLE if tables else ContentKind.COLUMNS if columns else ContentKind.TEXT
    return kind, ", ".join(parts)


def _graphics_reason(profile: PageProfile, t: RoutingThresholds) -> str | None:
    """Why the page carries a drawing that only a vision model can read, or None."""
    if profile.vector_paths >= t.min_graphic_paths:
        return f"{profile.vector_paths} drawn paths: a chart, diagram or ruled table"
    shapes = len(profile.shape_boxes)
    if shapes >= t.min_graphic_shapes and profile.shape_coverage >= t.min_graphic_area:
        return f"{shapes} drawn shapes cover {profile.shape_coverage:.0%} of the page: a chart or diagram"
    return None


def figure_boxes(profile: PageProfile, thresholds: RoutingThresholds = RoutingThresholds()) -> list[Box]:
    """Pictures large enough to matter, with overlapping or touching ones merged into one figure."""
    page_area = profile.page_area
    if page_area <= 0:
        return []
    clipped = [_clip(image.box, profile.page_box) for image in profile.images]
    merged = merge_boxes([box for box in clipped if box is not None])
    return [box for box in merged if _area(box) / page_area >= thresholds.min_figure_area]


def merge_boxes(boxes: Iterable[Box], margin: float = 2.0) -> list[Box]:
    """Union boxes that overlap or lie within `margin` points of each other."""
    pending = list(boxes)
    merged: list[Box] = []
    while pending:
        current = pending.pop()
        changed = True
        while changed:
            changed = False
            for other in list(pending):
                if _touches(current, other, margin):
                    current = (
                        min(current[0], other[0]),
                        min(current[1], other[1]),
                        max(current[2], other[2]),
                        max(current[3], other[3]),
                    )
                    pending.remove(other)
                    changed = True
        merged.append(current)
    # Top of the page first, then left to right: reading order.
    return sorted(merged, key=lambda b: (-b[3], b[0]))


def coverage_ratio(boxes: Sequence[Box], page_box: Box, grid: int = 64) -> float:
    """Share of the page covered by the union of the boxes, measured on a grid."""
    left, bottom, right, top = page_box
    width, height = right - left, top - bottom
    if width <= 0 or height <= 0 or not boxes:
        return 0.0
    covered = [[False] * grid for _ in range(grid)]
    for box in boxes:
        clipped = _clip(box, page_box)
        if clipped is None:
            continue
        # A cell counts as covered when the box covers its centre.
        x0 = math.ceil((clipped[0] - left) / width * grid - 0.5)
        x1 = math.floor((clipped[2] - left) / width * grid - 0.5)
        y0 = math.ceil((clipped[1] - bottom) / height * grid - 0.5)
        y1 = math.floor((clipped[3] - bottom) / height * grid - 0.5)
        for row in range(max(0, y0), min(grid - 1, y1) + 1):
            for col in range(max(0, x0), min(grid - 1, x1) + 1):
                covered[row][col] = True
    return sum(map(sum, covered)) / (grid * grid)


def count_garbage(text: str) -> int:
    """Characters that mean the text layer did not decode: replacement characters,
    private-use code points and control characters."""
    count = 0
    for char in text:
        if char in "\r\n\t":
            continue
        code = ord(char)
        if char == "�" or 0xE000 <= code <= 0xF8FF or unicodedata.category(char) == "Cc":
            count += 1
    return count


def count_tabular_lines(text_boxes: Sequence[Box]) -> int:
    """Count text lines that contain a column-sized gap between two pieces of text.

    Boxes are grouped into lines by vertical overlap; a gap wider than 2.5 times the
    median text height (about four spaces) separates columns rather than words.
    """
    boxes = [b for b in text_boxes if b[3] > b[1] and b[2] > b[0]]
    if not boxes:
        return 0
    heights = sorted(b[3] - b[1] for b in boxes)
    column_gap = 2.5 * heights[len(heights) // 2]

    lines: list[list[Box]] = []
    for box in sorted(boxes, key=lambda b: -(b[1] + b[3]) / 2):
        center = (box[1] + box[3]) / 2
        if lines:
            last = lines[-1][0]
            if abs((last[1] + last[3]) / 2 - center) <= 0.5 * min(last[3] - last[1], box[3] - box[1]):
                lines[-1].append(box)
                continue
        lines.append([box])

    tabular = 0
    for line in lines:
        ordered = sorted(line, key=lambda b: b[0])
        if any(nxt[0] - cur[2] > column_gap for cur, nxt in zip(ordered, ordered[1:])):
            tabular += 1
    return tabular


def _area(box: Box) -> float:
    return max(0.0, box[2] - box[0]) * max(0.0, box[3] - box[1])


def _clip(box: Box, page_box: Box) -> Box | None:
    clipped = (max(box[0], page_box[0]), max(box[1], page_box[1]), min(box[2], page_box[2]), min(box[3], page_box[3]))
    return clipped if clipped[2] > clipped[0] and clipped[3] > clipped[1] else None


def _touches(a: Box, b: Box, margin: float) -> bool:
    return not (
        a[2] + margin < b[0] or b[2] + margin < a[0] or a[3] + margin < b[1] or b[3] + margin < a[1]
    )
