"""Builders for small in-memory test files."""

from __future__ import annotations

from dataclasses import dataclass, field
from io import BytesIO

from openpyxl import Workbook
from PIL import Image
from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    FloatObject,
    NameObject,
    NumberObject,
    StreamObject,
)


def make_image(size=(200, 100), image_format="PNG", mode="RGB", color="white") -> bytes:
    buffer = BytesIO()
    Image.new(mode, size, color).save(buffer, format=image_format)
    return buffer.getvalue()


def make_pdf(pages: int) -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=612, height=792)
    buffer = BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


@dataclass
class PdfPageSpec:
    """One page drawn with raw PDF operators, so tests control exactly what is on it.

    texts:  (x, y, text) lines in Helvetica 11 pt (a real, extractable text layer)
    images: (x, y, width, height) placements of a grey test image
    lines:  (x1, y1, x2, y2) stroked vector lines
    rects:  (x, y, width, height) stroked vector rectangles
    invisible_texts: (x, y, text) lines in text render mode 3, like a scanner's OCR layer
    form:   (scale, x, y) draws the images, lines and rects inside a form XObject placed
            with that scale and offset, as many producers do
    rotation: the page's /Rotate value
    """

    texts: list[tuple[float, float, str]] = field(default_factory=list)
    images: list[tuple[float, float, float, float]] = field(default_factory=list)
    lines: list[tuple[float, float, float, float]] = field(default_factory=list)
    rects: list[tuple[float, float, float, float]] = field(default_factory=list)
    invisible_texts: list[tuple[float, float, str]] = field(default_factory=list)
    form: tuple[float, float, float] | None = None
    rotation: int = 0


def _pdf_string(text: str) -> bytes:
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    return b"(" + escaped.encode("latin-1") + b")"


def make_rich_pdf(pages: list[PdfPageSpec], width: float = 612, height: float = 792) -> bytes:
    writer = PdfWriter()
    font = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
                NameObject("/Encoding"): NameObject("/WinAnsiEncoding"),
            }
        )
    )
    pixels = bytes((x * 7 + y * 3) % 256 for y in range(64) for x in range(64))
    image = StreamObject()
    image._data = pixels
    image.update(
        {
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Image"),
            NameObject("/Width"): NumberObject(64),
            NameObject("/Height"): NumberObject(64),
            NameObject("/ColorSpace"): NameObject("/DeviceGray"),
            NameObject("/BitsPerComponent"): NumberObject(8),
        }
    )
    image_ref = writer._add_object(image)

    for spec in pages:
        page = writer.add_blank_page(width=width, height=height)
        drawing: list[bytes] = []
        for x, y, w, h in spec.images:
            drawing.append(f"q {w} 0 0 {h} {x} {y} cm /Im1 Do Q".encode())
        for x1, y1, x2, y2 in spec.lines:
            drawing.append(f"{x1} {y1} m {x2} {y2} l S".encode())
        for x, y, w, h in spec.rects:
            drawing.append(f"{x} {y} {w} {h} re S".encode())
        xobjects = {NameObject("/Im1"): image_ref}
        if spec.form is None:
            ops = drawing
        else:
            form = DecodedStreamObject()
            form.set_data(b"\n".join(drawing))
            form.update(
                {
                    NameObject("/Type"): NameObject("/XObject"),
                    NameObject("/Subtype"): NameObject("/Form"),
                    NameObject("/BBox"): ArrayObject([FloatObject(v) for v in (0, 0, width, height)]),
                    NameObject("/Resources"): DictionaryObject(
                        {NameObject("/XObject"): DictionaryObject({NameObject("/Im1"): image_ref})}
                    ),
                }
            )
            xobjects[NameObject("/Fm1")] = writer._add_object(form)
            scale, x, y = spec.form
            ops = [f"q {scale} 0 0 {scale} {x} {y} cm /Fm1 Do Q".encode()]
        for x, y, text in spec.texts:
            ops.append(f"BT /F1 11 Tf {x} {y} Td ".encode() + _pdf_string(text) + b" Tj ET")
        for x, y, text in spec.invisible_texts:
            ops.append(f"BT 3 Tr /F1 11 Tf {x} {y} Td ".encode() + _pdf_string(text) + b" Tj ET")
        content = DecodedStreamObject()
        content.set_data(b"\n".join(ops))
        page[NameObject("/Contents")] = writer._add_object(content)
        page[NameObject("/Resources")] = DictionaryObject(
            {
                NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
                NameObject("/XObject"): DictionaryObject(xobjects),
            }
        )
        if spec.rotation:
            page.rotate(spec.rotation)
    buffer = BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def prose_lines(count: int, *, top: float = 740, x: float = 72) -> list[tuple[float, float, str]]:
    sentence = "The quarterly report describes revenue, costs and the outlook for next year."
    return [(x, top - i * 14, sentence) for i in range(count)]


def make_xlsx(sheets: dict[str, list[list[object]]]) -> bytes:
    workbook = Workbook()
    workbook.remove(workbook.active)
    for title, rows in sheets.items():
        sheet = workbook.create_sheet(title)
        for row in rows:
            sheet.append(row)
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()



# ----------------------------------------------------------------------------- workbook drawings

_XDR = "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"
_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG = "http://schemas.openxmlformats.org/package/2006/relationships"
_DRAWING_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/drawing"

_ANCHOR = (
    "<xdr:twoCellAnchor><xdr:from><xdr:col>0</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>0</xdr:row>"
    "<xdr:rowOff>0</xdr:rowOff></xdr:from><xdr:to><xdr:col>5</xdr:col><xdr:colOff>0</xdr:colOff>"
    "<xdr:row>10</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:to>{content}<xdr:clientData/></xdr:twoCellAnchor>"
)


def _xfrm(x: int, y: int, cx: int, cy: int, flip: str = "") -> str:
    return f'<a:xfrm{flip}><a:off x="{x}" y="{y}"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'


def shape_xml(shape_id: int, text: str, x: int, y: int, cx: int = 1_000_000, cy: int = 500_000, preset: str = "rect") -> str:
    """A DrawingML shape (xdr:sp) with text, at (x, y) EMU on the sheet."""
    body = f"<xdr:txBody><a:bodyPr/><a:p><a:r><a:t>{text}</a:t></a:r></a:p></xdr:txBody>" if text else ""
    return (
        f'<xdr:sp><xdr:nvSpPr><xdr:cNvPr id="{shape_id}" name="Shape {shape_id}"/><xdr:cNvSpPr/></xdr:nvSpPr>'
        f'<xdr:spPr>{_xfrm(x, y, cx, cy)}<a:prstGeom prst="{preset}"><a:avLst/></a:prstGeom></xdr:spPr>{body}</xdr:sp>'
    )


def connector_xml(
    shape_id: int,
    *,
    start: int | None = None,
    end: int | None = None,
    geometry: tuple[int, int, int, int] = (0, 0, 0, 0),
    flip: str = "",
    head: bool = False,
    tail: bool = True,
    as_shape: bool = False,
) -> str:
    """A connector glued to shapes `start`/`end` (a:stCxn/a:endCxn), or a loose line with only geometry.

    as_shape draws it as a plain xdr:sp line, the way people often draw arrows by hand.
    """
    arrows = ('<a:headEnd type="triangle"/>' if head else "") + ('<a:tailEnd type="triangle"/>' if tail else "")
    sp_pr = f'<xdr:spPr>{_xfrm(*geometry, flip=flip)}<a:prstGeom prst="{"line" if as_shape else "straightConnector1"}"><a:avLst/></a:prstGeom><a:ln>{arrows}</a:ln></xdr:spPr>'
    if as_shape:
        return f'<xdr:sp><xdr:nvSpPr><xdr:cNvPr id="{shape_id}" name="Line {shape_id}"/><xdr:cNvSpPr/></xdr:nvSpPr>{sp_pr}</xdr:sp>'
    glue = (f'<a:stCxn id="{start}" idx="0"/>' if start is not None else "") + (
        f'<a:endCxn id="{end}" idx="0"/>' if end is not None else ""
    )
    return (
        f'<xdr:cxnSp><xdr:nvCxnSpPr><xdr:cNvPr id="{shape_id}" name="Connector {shape_id}"/>'
        f"<xdr:cNvCxnSpPr>{glue}</xdr:cNvCxnSpPr></xdr:nvCxnSpPr>{sp_pr}</xdr:cxnSp>"
    )


def group_xml(*children: str, offset: tuple[int, int] = (0, 0), scale: float = 1.0) -> str:
    """A group (xdr:grpSp) whose children use their own coordinates, scaled and moved onto the sheet."""
    ox, oy = offset
    size = 10_000_000
    return (
        '<xdr:grpSp><xdr:nvGrpSpPr><xdr:cNvPr id="900" name="Group"/><xdr:cNvGrpSpPr/></xdr:nvGrpSpPr>'
        f'<xdr:grpSpPr><a:xfrm><a:off x="{ox}" y="{oy}"/><a:ext cx="{int(size * scale)}" cy="{int(size * scale)}"/>'
        f'<a:chOff x="0" y="0"/><a:chExt cx="{size}" cy="{size}"/></a:xfrm></xdr:grpSpPr>{"".join(children)}</xdr:grpSp>'
    )


def add_drawing(xlsx: bytes, sheet_number: int, *elements: str) -> bytes:
    """Attach a drawing with the given shapes to sheet N (1-based), one anchor per element."""
    import zipfile

    anchors = "".join(_ANCHOR.format(content=e) for e in elements)
    drawing = f'<?xml version="1.0" encoding="UTF-8"?><xdr:wsDr xmlns:xdr="{_XDR}" xmlns:a="{_A}" xmlns:r="{_R}">{anchors}</xdr:wsDr>'
    sheet = f"xl/worksheets/sheet{sheet_number}.xml"
    rels = f"xl/worksheets/_rels/sheet{sheet_number}.xml.rels"
    part = f"xl/drawings/shapes{sheet_number}.xml"
    relationship = f'<Relationship Id="rIdShapes" Type="{_DRAWING_REL}" Target="../drawings/shapes{sheet_number}.xml"/>'

    source = zipfile.ZipFile(BytesIO(xlsx))
    out = BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
        names = source.namelist()
        for name in names:
            data = source.read(name)
            if name == sheet:
                data = data.replace(b"</worksheet>", f'<drawing xmlns:r="{_R}" r:id="rIdShapes"/></worksheet>'.encode())
            elif name == rels:
                data = data.replace(b"</Relationships>", f"{relationship}</Relationships>".encode())
            elif name == "[Content_Types].xml":
                override = (
                    f'<Override PartName="/{part}" '
                    'ContentType="application/vnd.openxmlformats-officedocument.drawing+xml"/></Types>'
                )
                data = data.replace(b"</Types>", override.encode())
            target.writestr(name, data)
        if rels not in names:
            target.writestr(rels, f'<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="{_PKG}">{relationship}</Relationships>')
        target.writestr(part, drawing)
    return out.getvalue()
