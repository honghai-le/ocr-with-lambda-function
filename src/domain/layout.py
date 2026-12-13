"""Recover tables and text columns from where the words sit on a born-digital page.

A born-digital PDF places every word at exact coordinates, so rows and columns can be
read with geometry alone, the way Tabula's "stream" and "lattice" modes do. No model,
no rendering:

- lines:   words whose vertical centres line up
- pieces:  parts of a line separated by a column-sized gap or by a vertical ruling line
- grids:   three or more nearby lines split into pieces. A ruled table takes its columns
           from its vertical ruling lines; any other grid takes them from the strips of
           white space that no piece crosses.

Routing then decides whether a grid is a table, text in columns, or neither (and the
page goes to Claude). Pure geometry: infrastructure measures the words and the lines.
Coordinates are PDF points, origin at the bottom left: (left, bottom, right, top).
"""

from __future__ import annotations

import statistics
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

Box = tuple[float, float, float, float]

# A gap wider than this many line heights separates columns, not words (about four spaces).
COLUMN_GAP = 1.5
# A grid needs at least this many lines split into columns.
MIN_GRID_LINES = 3
# Lines further apart than this many line heights, with no ruling line between them,
# do not belong to the same grid.
MAX_LINE_GAP = 2.0
# A grid may hold this many consecutive lines without a column gap: a section row in a
# table, or a paragraph end in one column.
MAX_SINGLE_LINES = 2
# White space narrower than this many line heights is not a column boundary.
MIN_GUTTER = 0.5
# The first lines of a grid may hold a heading that spans several columns.
HEADER_LINES = 2
# A vertical ruling line is a column boundary when it runs along this share of the grid.
MIN_RULE_COVERAGE = 0.8
# A horizontal ruling line belongs to a grid when it runs along this share of its width.
MIN_RULE_WIDTH = 0.6
# Space between two lines this many line heights wider than usual ends a paragraph.
PARAGRAPH_GAP = 0.5


@dataclass(frozen=True)
class Word:
    text: str
    box: Box
    order: int = 0  # position in the content stream, for reading order outside grids


@dataclass(frozen=True)
class Rule:
    """A straight ruling line: horizontal at y = `at` from x = start to end, or vertical
    at x = `at` from y = start to end."""

    horizontal: bool
    at: float
    start: float
    end: float


@dataclass(frozen=True)
class Line:
    words: tuple[Word, ...]  # left to right

    @property
    def box(self) -> Box:
        return _union(word.box for word in self.words)

    @property
    def text(self) -> str:
        return " ".join(word.text for word in self.words)


@dataclass(frozen=True)
class Grid:
    """Nearby lines that share columns: a table, or a passage of text in columns."""

    box: Box
    rows: tuple[tuple[str, ...], ...]
    column_edges: tuple[float, ...]
    first_line: int  # index of the grid's first and last line in Layout.lines
    last_line: int
    ruled: bool = False  # columns taken from vertical ruling lines
    spanning: int = 0  # pieces below the header lines that cross a column boundary
    merged: int = 0  # unruled lines where two separate pieces fell into one column

    @property
    def columns(self) -> int:
        return len(self.column_edges) - 1

    @property
    def fill_ratio(self) -> float:
        """Share of cells that hold text, in rows that hold any (empty rows are paragraph breaks)."""
        cells = [cell for row in self.rows if any(row) for cell in row]
        return sum(1 for cell in cells if cell) / len(cells) if cells else 0.0

    @property
    def column_words(self) -> tuple[float, ...]:
        """Average number of words per non-empty cell, for each column."""
        result = []
        for column in range(self.columns):
            cells = [row[column] for row in self.rows if row[column]]
            result.append(sum(len(cell.split()) for cell in cells) / len(cells) if cells else 0.0)
        return tuple(result)

    @property
    def column_widths(self) -> tuple[float, ...]:
        return tuple(b - a for a, b in zip(self.column_edges, self.column_edges[1:]))


@dataclass(frozen=True)
class Layout:
    lines: tuple[Line, ...]  # top to bottom
    grids: tuple[Grid, ...]  # top to bottom, never overlapping
    tabular_lines: int  # lines split into columns that belong to no grid


def read_layout(words: Sequence[Word], rules: Sequence[Rule] = ()) -> Layout:
    lines = group_lines(words)
    if not lines:
        return Layout((), (), 0)
    height = statistics.median(line.box[3] - line.box[1] for line in lines)
    rules = merge_rules(rules)
    verticals = [rule for rule in rules if not rule.horizontal]
    pieces = [split_line(line, COLUMN_GAP * height, verticals) for line in lines]
    row_rules = [rule.at for rule in rules if rule.horizontal]

    grids: list[Grid] = []
    for first, last in _runs(lines, pieces, height, row_rules):
        floor = grids[-1].last_line + 1 if grids else 0
        grid = _grid(lines, pieces, max(first, floor), last, rules, height, floor=floor)
        if grid is not None:
            grids.append(grid)
    in_grid = {i for grid in grids for i in range(grid.first_line, grid.last_line + 1)}
    tabular = sum(1 for i, line_pieces in enumerate(pieces) if len(line_pieces) > 1 and i not in in_grid)
    return Layout(tuple(lines), tuple(grids), tabular)


def group_lines(words: Sequence[Word]) -> list[Line]:
    """Words whose vertical centres lie within half a line height of each other form a line."""
    lines: list[list[Word]] = []
    for word in sorted(words, key=lambda w: -_center_y(w.box)):
        height = word.box[3] - word.box[1]
        if lines:
            anchor = lines[-1][0].box
            if abs(_center_y(anchor) - _center_y(word.box)) <= 0.5 * min(anchor[3] - anchor[1], height):
                lines[-1].append(word)
                continue
        lines.append([word])
    return [Line(tuple(sorted(line, key=lambda w: w.box[0]))) for line in lines]


def split_line(line: Line, gap: float, verticals: Sequence[Rule] = ()) -> list[tuple[Word, ...]]:
    """Cut a line where the space between two words is column-sized or holds a vertical rule."""
    middle = _center_y(line.box)
    pieces: list[list[Word]] = [[line.words[0]]]
    for previous, word in zip(line.words, line.words[1:]):
        ruled = any(
            rule.start <= middle <= rule.end
            and max(previous.box[2] - 2, _center_x(previous.box)) < rule.at < min(word.box[0] + 2, _center_x(word.box))
            for rule in verticals
        )
        if ruled or word.box[0] - previous.box[2] > gap:
            pieces.append([word])
        else:
            pieces[-1].append(word)
    return [tuple(piece) for piece in pieces]


def merge_rules(rules: Iterable[Rule], tolerance: float = 1.0, join: float = 2.0) -> list[Rule]:
    """Join collinear segments that touch: many producers draw a border cell by cell."""
    groups: dict[bool, list[list[Rule]]] = {True: [], False: []}
    for rule in sorted(rules, key=lambda r: (r.horizontal, r.at)):
        same = groups[rule.horizontal]
        if same and rule.at - same[-1][-1].at <= tolerance:
            same[-1].append(rule)
        else:
            same.append([rule])
    merged: list[Rule] = []
    for horizontal, lines in groups.items():
        for group in lines:
            at = statistics.fmean(rule.at for rule in group)
            spans = sorted((rule.start, rule.end) for rule in group)
            start, end = spans[0]
            for a, b in spans[1:]:
                if a <= end + join:
                    end = max(end, b)
                else:
                    merged.append(Rule(horizontal, at, start, end))
                    start, end = a, b
            merged.append(Rule(horizontal, at, start, end))
    return merged


def stream_text(lines: Sequence[Line]) -> str:
    """Lines outside any grid, in content-stream order (as the PDF's text layer reads them):
    a line break wherever the next word sits on another line, so text in uneven columns
    stays column by column."""
    placed = sorted(
        (word.order, index, word.box[0], word.text) for index, line in enumerate(lines) for word in line.words
    )
    parts: list[str] = []
    previous = None
    for _, index, _, text in placed:
        if previous is not None:
            parts.append(" " if index == previous else "\n")
        parts.append(text)
        previous = index
    return "".join(parts)


def column_texts(grid: Grid) -> list[str]:
    """A grid of text columns read column by column; an empty cell ends a paragraph."""
    texts = []
    for column in range(grid.columns):
        paragraphs: list[list[str]] = [[]]
        for row in grid.rows:
            if row[column]:
                paragraphs[-1].append(row[column])
            elif paragraphs[-1]:
                paragraphs.append([])
        texts.append("\n\n".join("\n".join(p) for p in paragraphs if p))
    return [text for text in texts if text]


def _runs(
    lines: Sequence[Line], pieces: Sequence[list], height: float, row_rules: Sequence[float]
) -> list[tuple[int, int]]:
    """Runs of nearby lines, most of them split into columns: candidate grids."""
    runs: list[list[int]] = []
    current: list[int] = []  # lines of the current run that are split into columns
    singles = 0
    for index, line in enumerate(lines):
        split = len(pieces[index]) > 1
        if current:
            above = lines[index - 1].box[1]
            apart = above - line.box[3] > MAX_LINE_GAP * height and not any(
                line.box[3] <= y <= above for y in row_rules
            )
            if apart or (not split and singles >= MAX_SINGLE_LINES):
                runs.append(current)
                current, singles = [], 0
        if split:
            current.append(index)
            singles = 0
        elif current:
            singles += 1
    if current:
        runs.append(current)
    return [(run[0], run[-1]) for run in runs if len(run) >= MIN_GRID_LINES]


def _grid(
    lines: Sequence[Line],
    pieces: Sequence[list],
    first: int,
    last: int,
    rules: Sequence[Rule],
    height: float,
    *,
    floor: int = 0,
) -> Grid | None:
    if last - first + 1 < MIN_GRID_LINES:
        return None
    box = _union(lines[i].box for i in range(first, last + 1))
    horizontals = _horizontal_rules(rules, box, height)
    left = min([box[0], *(rule.start for rule in horizontals)])
    right = max([box[2], *(rule.end for rule in horizontals)])

    # Vertical rules that run along most of the grid, grouped by position.
    by_x: dict[float, list[Rule]] = {}
    for rule in rules:
        if not rule.horizontal and left - height <= rule.at <= right + height:
            key = next((x for x in by_x if abs(x - rule.at) <= 2.0), rule.at)
            by_x.setdefault(key, []).append(rule)
    tall = max(box[3] - box[1], 1.0)
    columns_at = {
        x: group
        for x, group in by_x.items()
        if sum(_overlap(r.start, r.end, box[1], box[3]) for r in group) >= MIN_RULE_COVERAGE * tall
    }
    ruled = len(columns_at) >= 3
    verticals: list[Rule] = []
    if ruled:
        # Every line inside the border belongs to the table: wrapped cells, a title row.
        verticals = [rule for group in columns_at.values() for rule in group]
        bottom, top = min(r.start for r in verticals), max(r.end for r in verticals)
        while first > floor and bottom < _center_y(lines[first - 1].box) < top:
            first -= 1
        while last + 1 < len(lines) and bottom < _center_y(lines[last + 1].box) < top:
            last += 1
        box = _union(lines[i].box for i in range(first, last + 1))
        horizontals = _horizontal_rules(rules, box, height)
        edges = sorted(columns_at)
        if box[0] < edges[0] - 1:
            edges.insert(0, box[0])
        if box[2] > edges[-1] + 1:
            edges.append(box[2])
    else:
        edges = _gutter_edges([pieces[i] for i in range(first, last + 1)], box, height)
    if len(edges) < 3:
        return None

    count = len(edges) - 1
    cells_by_line: list[list[list[str]]] = []
    spanning = merged = 0
    for position, index in enumerate(range(first, last + 1)):
        cells: list[list[str]] = [[] for _ in range(count)]
        for piece in pieces[index]:
            start, end = piece[0].box[0], piece[-1].box[2]
            hits = [
                c for c in range(count) if _overlap(start, end, edges[c], edges[c + 1]) > max(1.0, 0.15 * (end - start))
            ]
            if not hits:
                middle = (start + end) / 2
                hits = [min(range(count), key=lambda c: abs((edges[c] + edges[c + 1]) / 2 - middle))]
            if len(hits) > 1 and position >= HEADER_LINES:
                spanning += 1
            if cells[hits[0]] and not ruled:
                merged += 1
            cells[hits[0]].append(" ".join(word.text for word in piece))
        cells_by_line.append(cells)

    grid_lines = [lines[i] for i in range(first, last + 1)]
    gaps = [above.box[1] - below.box[3] for above, below in zip(grid_lines, grid_lines[1:])]
    usual = statistics.median(gaps) if gaps else 0.0
    breaks = {k for k, gap in enumerate(gaps, start=1) if gap > usual + PARAGRAPH_GAP * height}
    row_rules = [rule.at for rule in horizontals] if ruled else []
    rows = _rows(grid_lines, cells_by_line, row_rules, breaks)

    # The grid's box takes in its ruling lines (borders, header rules); vertical ones are
    # clipped to a line height around the text, so a page frame does not swallow the page.
    xs = [box[0], box[2], *columns_at]
    xs += [v for rule in horizontals for v in (rule.start, rule.end)]
    ys = [box[1], box[3], *(rule.at for rule in horizontals)]
    ys += [min(max(v, box[1] - height), box[3] + height) for rule in verticals for v in (rule.start, rule.end)]
    return Grid(
        box=(min(xs), min(ys), max(xs), max(ys)),
        rows=rows,
        column_edges=tuple(edges),
        first_line=first,
        last_line=last,
        ruled=ruled,
        spanning=spanning,
        merged=merged,
    )


def _rows(
    lines: Sequence[Line],
    cells_by_line: list[list[list[str]]],
    row_rules: Sequence[float],
    breaks: set[int] = frozenset(),
) -> tuple[tuple[str, ...], ...]:
    """One row per line, except in a table ruled between its rows: there the lines of a
    wrapped cell (lines that fill fewer cells than the first line of their row) join it.
    If a row holds a second line as full as its first, the rules do not separate rows,
    so every line stays a row of its own. An empty row marks a wider space before a line
    (`breaks`): a paragraph break in text columns, dropped from a Markdown table."""
    rule_ys = _distinct(row_rules)
    bands = [sum(1 for y in rule_ys if y > _center_y(line.box)) for line in lines]
    filled = [sum(1 for cell in cells if cell) for cells in cells_by_line]
    starts = [k == 0 or bands[k] != bands[k - 1] for k in range(len(lines))]
    row_start = 0
    wrapped = len(set(bands)) >= 2
    for k in range(len(lines)):
        if starts[k]:
            row_start = k
        elif filled[k] >= filled[row_start]:
            wrapped = False

    rows: list[list[list[str]]] = []
    for k, cells in enumerate(cells_by_line):
        if wrapped and not starts[k]:
            for column, parts in enumerate(cells):
                rows[-1][column].extend(parts)
            continue
        if k in breaks:
            rows.append([[] for _ in cells])
        rows.append([list(parts) for parts in cells])
    return tuple(tuple(" ".join(parts) for parts in row) for row in rows)


def _horizontal_rules(rules: Sequence[Rule], box: Box, height: float) -> list[Rule]:
    width = max(box[2] - box[0], 1.0)
    return [
        rule
        for rule in rules
        if rule.horizontal
        and box[1] - height <= rule.at <= box[3] + height
        and _overlap(rule.start, rule.end, box[0], box[2]) >= MIN_RULE_WIDTH * width
    ]


def _gutter_edges(run_pieces: Sequence[list], box: Box, height: float) -> list[float]:
    """Column edges at the middle of each vertical strip of white space that no piece of
    a split line crosses. Lines that are not split (a heading, a paragraph end) are ignored."""
    spans = sorted((piece[0].box[0], piece[-1].box[2]) for pieces in run_pieces if len(pieces) > 1 for piece in pieces)
    covered: list[list[float]] = []
    for left, right in spans:
        if covered and left <= covered[-1][1] + MIN_GUTTER * height:
            covered[-1][1] = max(covered[-1][1], right)
        else:
            covered.append([left, right])
    inner = [(a[1] + b[0]) / 2 for a, b in zip(covered, covered[1:])]
    return [box[0], *inner, box[2]]


def _distinct(values: Iterable[float], tolerance: float = 2.0) -> list[float]:
    result: list[float] = []
    for value in sorted(values):
        if not result or value - result[-1] > tolerance:
            result.append(value)
    return result


def _overlap(a0: float, a1: float, b0: float, b1: float) -> float:
    return max(0.0, min(a1, b1) - max(a0, b0))


def _union(boxes: Iterable[Box]) -> Box:
    boxes = list(boxes)
    return (
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    )


def _center_x(box: Box) -> float:
    return (box[0] + box[2]) / 2


def _center_y(box: Box) -> float:
    return (box[1] + box[3]) / 2
