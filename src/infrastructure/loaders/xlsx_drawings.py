"""Read what a workbook draws on each sheet, straight from its OOXML parts.

openpyxl reads cells, but not shapes or connectors, and in read-only mode not charts
or pictures either. These parts hold exact data, so no model is needed:

- charts      xl/charts/chartN.xml: type, title, series names, categories and values
- shapes      xl/drawings/drawingN.xml: shape text, and connectors that name the
              shapes they join (a:stCxn / a:endCxn), arrowheads at either end
- SmartArt    xl/diagrams/dataN.xml: items and their parent-child links
- pictures    which embedded image sits on which sheet

The parts are untrusted input, so XML is parsed with defusedxml.
"""

from __future__ import annotations

import logging
import math
import posixpath
import re
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from xml.etree.ElementTree import Element

from defusedxml.ElementTree import fromstring
from openpyxl.utils.cell import range_boundaries

from domain.figures import Arrow, ChartData, ChartSeries, Diagram, DiagramEdge, DiagramNode

logger = logging.getLogger(__name__)

NS = {
    "main": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "rel": "http://schemas.openxmlformats.org/package/2006/relationships",
    "xdr": "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "c": "http://schemas.openxmlformats.org/drawingml/2006/chart",
    "dgm": "http://schemas.openxmlformats.org/drawingml/2006/diagram",
    "mc": "http://schemas.openxmlformats.org/markup-compatibility/2006",
}
_R_ID = f"{{{NS['r']}}}id"
_R_EMBED = f"{{{NS['r']}}}embed"
_R_DM = f"{{{NS['r']}}}dm"
_CHART_URI = NS["c"]
_SMARTART_URI = NS["dgm"]

# Preset geometries drawn as plain lines: users often draw "connectors" this way.
_LINE_PRESETS = re.compile(r"^(line|straightConnector1|bentConnector[2-5]|curvedConnector[2-5])$")
_SHAPES = {
    "roundRect": "round",
    "flowChartAlternateProcess": "round",
    "flowChartTerminator": "stadium",
    "ellipse": "circle",
    "flowChartConnector": "circle",
    "diamond": "diamond",
    "flowChartDecision": "diamond",
    "parallelogram": "parallelogram",
    "flowChartInputOutput": "parallelogram",
    "can": "cylinder",
    "flowChartMagneticDisk": "cylinder",
}
# A line end within this distance of a shape counts as touching it: 0.15 inch in EMU.
_SNAP_EMU = 137_160


@dataclass(frozen=True)
class SheetPicture:
    media_path: str  # e.g. "xl/media/image1.png"
    name: str = ""
    description: str = ""  # the picture's alt text


@dataclass
class SheetDrawing:
    sheet_title: str
    charts: list[ChartData] = field(default_factory=list)
    diagrams: list[Diagram] = field(default_factory=list)
    shape_texts: list[str] = field(default_factory=list)  # text in shapes that are not part of a diagram
    pictures: list[SheetPicture] = field(default_factory=list)
    unsupported: list[str] = field(default_factory=list)  # e.g. "chart type 'waterfall'"


# Resolves a formula reference such as "'Sales 2025'!$B$2:$B$5" to cell values.
RangeResolver = Callable[[str], list[object]]


def read_sheet_drawings(archive: zipfile.ZipFile, resolve: RangeResolver) -> list[SheetDrawing]:
    """One SheetDrawing per sheet, in workbook order (chartsheets included)."""
    package = _Package(archive)
    workbook_part = package.target_of("", "officeDocument") or "xl/workbook.xml"
    workbook = package.xml(workbook_part)
    if workbook is None:
        return []
    workbook_rels = package.rels(workbook_part)
    drawings = []
    for sheet in workbook.iterfind("main:sheets/main:sheet", NS):
        title = sheet.get("name", "")
        rel = workbook_rels.get(sheet.get(_R_ID, ""))
        drawing = SheetDrawing(title)
        if rel is not None:
            sheet_part = rel[1]
            for rel_type, target in package.rels(sheet_part).values():
                if rel_type.endswith("/drawing"):
                    _read_drawing(package, target, drawing, resolve)
        drawings.append(drawing)
    return drawings


class _Package:
    def __init__(self, archive: zipfile.ZipFile) -> None:
        self._archive = archive
        self._names = set(archive.namelist())

    def xml(self, part: str) -> Element | None:
        if part not in self._names:
            return None
        try:
            return fromstring(self._archive.read(part))
        except Exception as exc:  # malformed part: skip it, keep the rest of the workbook
            logger.warning("Skipping unreadable part %s: %s", part, exc)
            return None

    def rels(self, part: str) -> dict[str, tuple[str, str]]:
        """Relationship id -> (type, target part) for internal targets of `part`."""
        folder, name = posixpath.split(part)
        root = self.xml(posixpath.join(folder, "_rels", f"{name}.rels"))
        if root is None:
            return {}
        rels = {}
        for rel in root.iterfind("rel:Relationship", NS):
            if rel.get("TargetMode") == "External":
                continue
            target = rel.get("Target", "")
            resolved = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join(folder, target))
            rels[rel.get("Id", "")] = (rel.get("Type", ""), resolved)
        return rels

    def target_of(self, part: str, type_suffix: str) -> str | None:
        return next((t for rt, t in self.rels(part).values() if rt.endswith(f"/{type_suffix}")), None)


# ----------------------------------------------------------------------------- drawings


@dataclass
class _Shape:
    id: str
    name: str
    text: str
    description: str
    preset: str
    box: tuple[float, float, float, float] | None  # left, top, right, bottom in EMU


@dataclass
class _Line:
    start_id: str | None
    end_id: str | None
    start: tuple[float, float] | None
    end: tuple[float, float] | None
    head: bool  # arrowhead at the start
    tail: bool  # arrowhead at the end


# Maps a point in a group's child coordinates to sheet coordinates (EMU).
_Transform = Callable[[float, float], tuple[float, float]]


def _identity(x: float, y: float) -> tuple[float, float]:
    return x, y


def _read_drawing(package: _Package, part: str, drawing: SheetDrawing, resolve: RangeResolver) -> None:
    root = package.xml(part)
    if root is None:
        return
    rels = package.rels(part)
    shapes: list[_Shape] = []
    lines: list[_Line] = []
    for anchor in root:
        for element in _anchor_content(anchor):
            _collect(element, _identity, package, rels, drawing, shapes, lines, resolve)
    _build_diagram(shapes, lines, drawing)


def _anchor_content(anchor: Element) -> Iterator[Element]:
    for child in anchor:
        if child.tag == f"{{{NS['mc']}}}AlternateContent":
            choice = _first(child, "mc:Choice", "mc:Fallback")
            if choice is not None:
                yield from choice
        else:
            yield child


def _collect(
    element: Element,
    transform: _Transform,
    package: _Package,
    rels: dict[str, tuple[str, str]],
    drawing: SheetDrawing,
    shapes: list[_Shape],
    lines: list[_Line],
    resolve: RangeResolver,
) -> None:
    tag = element.tag.rsplit("}", 1)[-1]
    if tag == "grpSp":
        child_transform = _group_transform(element, transform)
        for child in element:
            _collect(child, child_transform, package, rels, drawing, shapes, lines, resolve)
    elif tag == "sp":
        preset = _preset(element)
        text = _text(element.find("xdr:txBody", NS))
        if _LINE_PRESETS.match(preset) and not text:
            lines.append(_line(element, transform, glued=False))
        else:
            props = element.find("xdr:nvSpPr/xdr:cNvPr", NS)
            shapes.append(
                _Shape(
                    id=props.get("id", "") if props is not None else "",
                    name=props.get("name", "") if props is not None else "",
                    text=text,
                    description=(props.get("descr", "") if props is not None else "").strip(),
                    preset=preset,
                    box=_box(element.find("xdr:spPr/a:xfrm", NS), transform),
                )
            )
    elif tag == "cxnSp":
        lines.append(_line(element, transform, glued=True))
    elif tag == "pic":
        blip = element.find("xdr:blipFill/a:blip", NS)
        props = element.find("xdr:nvPicPr/xdr:cNvPr", NS)
        rel = rels.get(blip.get(_R_EMBED, "")) if blip is not None else None
        if rel is not None:
            drawing.pictures.append(
                SheetPicture(
                    media_path=rel[1],
                    name=props.get("name", "") if props is not None else "",
                    description=(props.get("descr", "") if props is not None else "").strip(),
                )
            )
    elif tag == "graphicFrame":
        data = element.find("a:graphic/a:graphicData", NS)
        uri = data.get("uri", "") if data is not None else ""
        if uri == _CHART_URI:
            chart_ref = data.find("c:chart", NS)
            rel = rels.get(chart_ref.get(_R_ID, "")) if chart_ref is not None else None
            chart_root = package.xml(rel[1]) if rel is not None else None
            if chart_root is not None:
                chart = _read_chart(chart_root, resolve)
                if chart is None:
                    drawing.unsupported.append("a chart with no readable series")
                else:
                    drawing.charts.append(chart)
        elif uri == _SMARTART_URI:
            ids = data.find("dgm:relIds", NS)
            rel = rels.get(ids.get(_R_DM, "")) if ids is not None else None
            model = package.xml(rel[1]) if rel is not None else None
            diagram = _read_smartart(model) if model is not None else None
            if diagram is None:
                drawing.unsupported.append("a SmartArt graphic with no readable items")
            else:
                drawing.diagrams.append(diagram)
        else:
            drawing.unsupported.append(f"a graphic of type {uri or 'unknown'}")


def _first(element: Element, *paths: str) -> Element | None:
    """The first of `paths` that exists (Element truthiness means "has children", so no `or`)."""
    for path in paths:
        found = element.find(path, NS)
        if found is not None:
            return found
    return None


def _preset(element: Element) -> str:
    geometry = element.find("xdr:spPr/a:prstGeom", NS)
    return geometry.get("prst", "") if geometry is not None else ""


def _text(body: Element | None) -> str:
    if body is None:
        return ""
    paragraphs = ["".join(t.text or "" for t in p.iter(f"{{{NS['a']}}}t")) for p in body.iterfind("a:p", NS)]
    return "\n".join(p.strip() for p in paragraphs if p.strip())


def _xfrm(xfrm: Element | None) -> tuple[float, float, float, float, float, bool, bool] | None:
    if xfrm is None:
        return None
    off, ext = xfrm.find("a:off", NS), xfrm.find("a:ext", NS)
    if off is None or ext is None:
        return None
    return (
        float(off.get("x", 0)),
        float(off.get("y", 0)),
        float(ext.get("cx", 0)),
        float(ext.get("cy", 0)),
        float(xfrm.get("rot", 0)) / 60000.0,
        xfrm.get("flipH") == "1",
        xfrm.get("flipV") == "1",
    )


def _box(xfrm_element: Element | None, transform: _Transform) -> tuple[float, float, float, float] | None:
    xfrm = _xfrm(xfrm_element)
    if xfrm is None:
        return None
    x, y, cx, cy = xfrm[:4]
    corners = [transform(x, y), transform(x + cx, y + cy)]
    xs, ys = [p[0] for p in corners], [p[1] for p in corners]
    return (min(xs), min(ys), max(xs), max(ys))


def _group_transform(group: Element, parent: _Transform) -> _Transform:
    xfrm = group.find("xdr:grpSpPr/a:xfrm", NS)
    if xfrm is None:
        return parent
    off, ext = xfrm.find("a:off", NS), xfrm.find("a:ext", NS)
    ch_off, ch_ext = xfrm.find("a:chOff", NS), xfrm.find("a:chExt", NS)
    if None in (off, ext, ch_off, ch_ext):
        return parent
    ox, oy = float(off.get("x", 0)), float(off.get("y", 0))
    sx = float(ext.get("cx", 0)) / (float(ch_ext.get("cx", 0)) or 1.0)
    sy = float(ext.get("cy", 0)) / (float(ch_ext.get("cy", 0)) or 1.0)
    cx, cy = float(ch_off.get("x", 0)), float(ch_off.get("y", 0))
    return lambda x, y: parent(ox + (x - cx) * sx, oy + (y - cy) * sy)


def _line(element: Element, transform: _Transform, *, glued: bool) -> _Line:
    start_id = end_id = None
    if glued:
        props = element.find("xdr:nvCxnSpPr/xdr:cNvCxnSpPr", NS)
        if props is not None:
            start = props.find("a:stCxn", NS)
            end = props.find("a:endCxn", NS)
            start_id = start.get("id") if start is not None else None
            end_id = end.get("id") if end is not None else None
    outline = element.find("xdr:spPr/a:ln", NS)

    def arrow(tag: str) -> bool:
        end = outline.find(f"a:{tag}", NS) if outline is not None else None
        return end is not None and end.get("type", "none") != "none"

    start_point = end_point = None
    xfrm = _xfrm(element.find("xdr:spPr/a:xfrm", NS))
    if xfrm is not None:
        x, y, cx, cy, rotation, flip_h, flip_v = xfrm
        x0, x1 = (x + cx, x) if flip_h else (x, x + cx)
        y0, y1 = (y + cy, y) if flip_v else (y, y + cy)
        if rotation:
            centre = (x + cx / 2, y + cy / 2)
            (x0, y0), (x1, y1) = _rotate((x0, y0), centre, rotation), _rotate((x1, y1), centre, rotation)
        start_point, end_point = transform(x0, y0), transform(x1, y1)
    return _Line(start_id, end_id, start_point, end_point, head=arrow("headEnd"), tail=arrow("tailEnd"))


def _rotate(point: tuple[float, float], centre: tuple[float, float], degrees: float) -> tuple[float, float]:
    angle = math.radians(degrees)
    dx, dy = point[0] - centre[0], point[1] - centre[1]
    return (centre[0] + dx * math.cos(angle) - dy * math.sin(angle), centre[1] + dx * math.sin(angle) + dy * math.cos(angle))


def _snap(point: tuple[float, float] | None, shapes: list[_Shape]) -> _Shape | None:
    """The shape a loose line end touches, if any."""
    if point is None:
        return None
    best, best_distance = None, float("inf")
    for shape in shapes:
        if shape.box is None:
            continue
        left, top, right, bottom = shape.box
        dx = max(left - point[0], 0.0, point[0] - right)
        dy = max(top - point[1], 0.0, point[1] - bottom)
        distance = math.hypot(dx, dy)
        if distance <= _SNAP_EMU and distance < best_distance:
            best, best_distance = shape, distance
    return best


def _build_diagram(shapes: list[_Shape], lines: list[_Line], drawing: SheetDrawing) -> None:
    by_id = {shape.id: shape for shape in shapes}
    edges: list[tuple[_Shape, _Shape, Arrow]] = []
    unattached = 0
    for line in lines:
        source = by_id.get(line.start_id or "") or _snap(line.start, shapes)
        target = by_id.get(line.end_id or "") or _snap(line.end, shapes)
        if source is None or target is None or source is target:
            unattached += 1
            continue
        arrow = (
            Arrow.BOTH if line.head and line.tail
            else Arrow.FORWARD if line.tail
            else Arrow.BACKWARD if line.head
            else Arrow.NONE
        )
        edges.append((source, target, arrow))

    connected = {id(s) for edge in edges for s in edge[:2]}
    if not edges:
        drawing.shape_texts.extend(s.text for s in _reading_order(shapes) if s.text)
        return

    nodes = [s for s in shapes if id(s) in connected]
    loose_text = [s.text for s in _reading_order(shapes) if id(s) not in connected and s.text]
    boxes = [s.box for s in nodes if s.box is not None]
    direction = "TD"
    if boxes:
        width = max(b[2] for b in boxes) - min(b[0] for b in boxes)
        height = max(b[3] for b in boxes) - min(b[1] for b in boxes)
        direction = "LR" if width > height * 1.5 else "TD"

    drawing.diagrams.append(
        Diagram(
            nodes=tuple(
                DiagramNode(f"n{s.id}", s.text or s.description or s.name, _SHAPES.get(s.preset, "rect"))
                for s in nodes
            ),
            edges=tuple(DiagramEdge(f"n{a.id}", f"n{b.id}", arrow) for a, b, arrow in edges),
            direction=direction,
            unattached_connectors=unattached,
        )
    )
    drawing.shape_texts.extend(loose_text)


def _reading_order(shapes: list[_Shape]) -> list[_Shape]:
    if any(s.box is None for s in shapes):
        return list(shapes)
    return sorted(shapes, key=lambda s: (s.box[1], s.box[0]))


# ----------------------------------------------------------------------------- SmartArt


def _read_smartart(model: Element) -> Diagram | None:
    points: dict[str, tuple[str, str]] = {}  # model id -> (type, text)
    for point in model.iterfind("dgm:ptLst/dgm:pt", NS):
        points[point.get("modelId", "")] = (point.get("type", "node"), _text(point.find("dgm:t", NS)))
    root = next((mid for mid, (kind, _) in points.items() if kind == "doc"), None)
    links = []
    for link in model.iterfind("dgm:cxnLst/dgm:cxn", NS):
        if link.get("type", "parOf") != "parOf":
            continue
        source, target = link.get("srcId", ""), link.get("destId", "")
        if points.get(target, ("", ""))[0] in ("node", "asst"):
            links.append((int(link.get("srcOrd", 0)), source, target))
    items = {mid for _, _, mid in links}
    if not items:
        return None
    ids = {mid: f"s{i}" for i, mid in enumerate(sorted(items, key=list(points).index), start=1)}
    nodes = tuple(DiagramNode(ids[mid], points[mid][1] or "(empty)", "round") for mid in ids)
    edges = tuple(
        DiagramEdge(ids[source], ids[target])
        for _, source, target in sorted(links, key=lambda link: link[0])
        if source != root and source in ids
    )
    return Diagram(nodes=nodes, edges=edges, kind="smartart")


# ----------------------------------------------------------------------------- charts


def _read_chart(root: Element, resolve: RangeResolver) -> ChartData | None:
    plot = root.find("c:chart/c:plotArea", NS)
    if plot is None:
        return None
    series: list[ChartSeries] = []
    chart_type = ""
    sources: list[str] = []
    for group in plot:
        tag = group.tag.rsplit("}", 1)[-1]
        if not tag.endswith("Chart"):
            continue
        kind = tag[: -len("Chart")].replace("3D", "").replace("ofPie", "pie")
        if kind == "bar":
            direction = group.find("c:barDir", NS)
            kind = "bar" if direction is not None and direction.get("val") == "bar" else "column"
        chart_type = chart_type or kind
        for ser in group.iterfind("c:ser", NS):
            name = _series_name(ser.find("c:tx", NS), resolve)
            categories_el = _first(ser, "c:cat", "c:xVal")
            values_el = _first(ser, "c:val", "c:yVal")
            categories, _ = _data(categories_el, resolve)
            values, formula = _data(values_el, resolve)
            if formula:
                sources.append(formula)
            numbers = tuple(_to_float(v) for v in values)
            labels = tuple(_label(c) for c in categories) or tuple(str(i + 1) for i in range(len(numbers)))
            series.append(ChartSeries(name or f"Series {len(series) + 1}", labels, numbers))
    if not series:
        return None
    title = _text(root.find("c:chart/c:title/c:tx/c:rich", NS)).replace("\n", " ")
    if not title and len(series) == 1 and root.find("c:chart/c:autoTitleDeleted[@val='1']", NS) is None:
        title = series[0].name
    return ChartData(chart_type=chart_type, title=title, series=tuple(series), source=", ".join(sources))


def _series_name(tx: Element | None, resolve: RangeResolver) -> str:
    if tx is None:
        return ""
    literal = tx.find("c:v", NS)
    if literal is not None:
        return (literal.text or "").strip()
    values, _ = _data(tx, resolve)
    return " ".join(_label(v) for v in values if v not in (None, "")).strip()


def _data(container: Element | None, resolve: RangeResolver) -> tuple[list[object], str]:
    """Values of a chart data reference: the cached values, else the cells the formula names."""
    if container is None:
        return [], ""
    for ref_tag, cache_tag in (
        ("numRef", "numCache"),
        ("strRef", "strCache"),
        ("multiLvlStrRef", "multiLvlStrCache"),
        ("numLit", None),
        ("strLit", None),
    ):
        ref = container.find(f"c:{ref_tag}", NS)
        if ref is None:
            continue
        formula_el = ref.find("c:f", NS)
        formula = (formula_el.text or "").strip() if formula_el is not None else ""
        cache = ref if cache_tag is None else ref.find(f"c:{cache_tag}", NS)
        if cache is not None and cache_tag == "multiLvlStrCache":
            cache = cache.find("c:lvl", NS)
        values = _cached(cache)
        if not values and formula:
            values = resolve(formula)
        return values, formula
    return [], ""


def _cached(cache: Element | None) -> list[object]:
    if cache is None:
        return []
    count_el = cache.find("c:ptCount", NS)
    points = [(int(pt.get("idx", 0)), pt.findtext("c:v", default="", namespaces=NS)) for pt in cache.iterfind("c:pt", NS)]
    count = int(count_el.get("val", 0)) if count_el is not None else 0
    count = max(count, max((i + 1 for i, _ in points), default=0))
    values: list[object] = [None] * count
    for index, value in points:
        values[index] = value
    return values


def _to_float(value: object) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _label(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    text = str(value).strip()
    try:
        number = float(text)
        return str(int(number)) if number.is_integer() and "." not in text.rstrip("0") else text
    except ValueError:
        return text


_REFERENCE = re.compile(r"^(?:'((?:[^']|'')+)'|([^'!]+))!(.+)$")


def make_range_resolver(sheets: dict[str, list[tuple]]) -> RangeResolver:
    """Resolve "Sheet!$A$1:$B$3" (single area) against rows read from the workbook."""

    def resolve(formula: str) -> list[object]:
        match = _REFERENCE.match(formula.strip().strip("()"))
        if not match:
            return []
        sheet = (match.group(1) or "").replace("''", "'") or match.group(2)
        rows = sheets.get(sheet)
        if rows is None:
            return []
        try:
            min_col, min_row, max_col, max_row = range_boundaries(match.group(3).replace("$", ""))
        except (TypeError, ValueError):
            return []
        values = []
        for row_index in range(min_row - 1, max_row):
            row = rows[row_index] if row_index < len(rows) else ()
            for col_index in range(min_col - 1, max_col):
                values.append(row[col_index] if col_index < len(row) else None)
        return values

    return resolve
