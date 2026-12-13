"""Charts and diagrams read from a workbook's XML, and how they are written."""

import io
import json
import zipfile

from defusedxml.ElementTree import fromstring
from openpyxl import Workbook
from openpyxl.chart import BarChart, LineChart, Reference
from openpyxl.drawing.image import Image as XLImage

from domain.figures import (
    Arrow,
    ChartData,
    ChartFormat,
    ChartSeries,
    Diagram,
    DiagramEdge,
    DiagramNode,
    chartjs_config,
    describe_chart,
    render_chart,
    render_mermaid,
)
from domain.models import ContentType, SourceFile, VisualInput
from domain.routing import ContentKind, Route
from infrastructure.loaders.image_normalizer import ImageNormalizer
from infrastructure.loaders.tabular_loaders import XlsxLoader
from infrastructure.loaders.xlsx_drawings import (
    _read_chart,
    _read_smartart,
    make_range_resolver,
    read_sheet_drawings,
)
from tests.factories import add_drawing, connector_xml, group_xml, make_image, make_xlsx, shape_xml

M = 1_000_000
SALES = [("Region", "Q1", "Q2"), ("EU", 10, 12.5), ("US", 20, 18)]


def loader(**options) -> XlsxLoader:
    normalizer = ImageNormalizer(max_long_edge=2576, max_bytes=3_750_000, max_frames=50)
    return XlsxLoader(normalizer, max_images=10, **options)


def drawings(data: bytes):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return read_sheet_drawings(archive, lambda formula: [])


def workbook_with_chart(chart_type=BarChart, *, picture: bool = False) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Sales 2025"
    for row in SALES:
        sheet.append(row)
    chart = chart_type()
    chart.title = "Revenue"
    chart.add_data(Reference(sheet, min_col=2, min_row=1, max_col=3, max_row=3), titles_from_data=True)
    chart.set_categories(Reference(sheet, min_col=1, min_row=2, max_row=3))
    sheet.add_chart(chart, "E2")
    if picture:
        sheet.add_image(XLImage(io.BytesIO(make_image())), "A10")
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


# ----------------------------------------------------------------------------- rendering

CHART = ChartData(
    "column",
    "Revenue",
    (ChartSeries("Q1", ("EU", "US"), (10.0, 20.0)), ChartSeries("Q2", ("EU", "US"), (12.5, None))),
)


class TestRendering:
    def test_chart_as_one_table(self):
        assert render_chart(CHART) == (
            "| Category | Q1 | Q2 |\n| --- | --- | --- |\n| EU | 10 | 12.5 |\n| US | 20 |  |"
        )

    def test_series_with_their_own_categories_get_their_own_table(self):
        chart = ChartData("line", "", (ChartSeries("A", ("x",), (1.0,)), ChartSeries("B", ("y",), (2.0,))))
        assert render_chart(chart).count("| Category |") == 2

    def test_chartjs(self):
        text = render_chart(CHART, ChartFormat.CHARTJS)
        assert text.startswith("```chartjs\n") and text.endswith("\n```")
        config = json.loads(text.removeprefix("```chartjs\n").removesuffix("\n```"))
        assert config["type"] == "bar"
        assert config["data"]["labels"] == ["EU", "US"]
        assert config["data"]["datasets"][0] == {"label": "Q1", "data": [10, 20]}
        assert config["options"]["plugins"]["title"]["text"] == "Revenue"

    def test_horizontal_bars_and_scatter(self):
        assert chartjs_config(ChartData("bar", "", CHART.series))["options"]["indexAxis"] == "y"
        scatter = chartjs_config(ChartData("scatter", "", (ChartSeries("S", ("1", "2.5"), (3.0, 4.0)),)))
        assert scatter["data"]["datasets"][0]["data"] == [{"x": 1, "y": 3}, {"x": 2.5, "y": 4}]

    def test_description(self):
        assert describe_chart(CHART).startswith("Column chart 'Revenue' with 2 series of 2 data points each")

    def test_mermaid(self):
        diagram = Diagram(
            nodes=(DiagramNode("a", 'Say "hi"', "stadium"), DiagramNode("b", "Two\nlines", "diamond")),
            edges=(DiagramEdge("a", "b", Arrow.BACKWARD, "back"), DiagramEdge("a", "b", Arrow.NONE)),
            direction="LR",
        )
        assert render_mermaid(diagram) == (
            "```mermaid\nflowchart LR\n"
            '    a(["Say #quot;hi#quot;"])\n'
            '    b{"Two<br>lines"}\n'
            '    b -->|"back"| a\n'
            "    a --- b\n```"
        )


# ----------------------------------------------------------------------------- charts


class TestCharts:
    def test_chart_without_cached_values_reads_the_cells(self):
        items = loader().load(SourceFile("c.xlsx", workbook_with_chart()))
        chart = items[1]
        assert (chart.content_type, chart.title) == (ContentType.DIAGRAM, "Chart: Revenue (Sales 2025)")
        assert chart.markdown == "| Category | Q1 | Q2 |\n| --- | --- | --- |\n| EU | 10 | 12.5 |\n| US | 20 | 18 |"
        assert "'Sales 2025'!$B$2:$B$3" in chart.description

    def test_line_chart_as_chartjs(self):
        items = loader(chart_format=ChartFormat.CHARTJS).load(SourceFile("c.xlsx", workbook_with_chart(LineChart)))
        assert '"type": "line"' in items[1].markdown

    def test_cached_values_win_over_cells(self):
        xml = b"""<c:chartSpace xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart"
            xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><c:chart>
          <c:autoTitleDeleted val="1"/><c:plotArea><c:barChart><c:barDir val="bar"/><c:ser>
            <c:tx><c:strRef><c:f>S!$B$1</c:f><c:strCache><c:pt idx="0"><c:v>Units</c:v></c:pt></c:strCache></c:strRef></c:tx>
            <c:cat><c:strRef><c:f>S!$A$2:$A$3</c:f><c:strCache><c:ptCount val="2"/>
              <c:pt idx="0"><c:v>North</c:v></c:pt><c:pt idx="1"><c:v>South</c:v></c:pt></c:strCache></c:strRef></c:cat>
            <c:val><c:numRef><c:f>S!$B$2:$B$3</c:f><c:numCache><c:ptCount val="2"/>
              <c:pt idx="1"><c:v>7</c:v></c:pt></c:numCache></c:numRef></c:val>
          </c:ser></c:barChart></c:plotArea></c:chart></c:chartSpace>"""
        chart = _read_chart(fromstring(xml), lambda formula: ["wrong", "wrong"])
        assert chart.chart_type == "bar" and chart.title == ""
        assert chart.series == (ChartSeries("Units", ("North", "South"), (None, 7.0)),)

    def test_range_resolver(self):
        resolve = make_range_resolver({"It's here": [("a", 1), ("b", 2)]})
        assert resolve("'It''s here'!$B$1:$B$2") == [1, 2]
        assert resolve("Missing!A1") == []
        assert resolve("not a reference") == []


# ----------------------------------------------------------------------------- diagrams


class TestDiagrams:
    def test_connectors_become_a_flowchart(self):
        data = add_drawing(
            make_xlsx({"Flow": [["a"]]}),
            1,
            shape_xml(2, "Start", 0, 0, preset="flowChartTerminator"),
            shape_xml(3, "Approved?", 0, 1 * M, preset="flowChartDecision"),
            shape_xml(4, "Ship", 0, 2 * M),
            shape_xml(6, "Rework", 2 * M, 1 * M, preset="roundRect"),
            shape_xml(8, "Note: draft only", 5 * M, 5 * M),
            connector_xml(5, start=2, end=3),  # glued at both ends
            connector_xml(7, geometry=(500_000, 1_500_000, 0, 500_000)),  # loose: snapped by position
            connector_xml(9, geometry=(1 * M, 1_250_000, 1 * M, 0), as_shape=True),  # a plain line shape
            connector_xml(10, geometry=(8 * M, 8 * M, M, M)),  # touches nothing
        )
        [drawing] = drawings(data)
        [diagram] = drawing.diagrams
        assert [(n.id, n.label, n.shape) for n in diagram.nodes] == [
            ("n2", "Start", "stadium"),
            ("n3", "Approved?", "diamond"),
            ("n4", "Ship", "rect"),
            ("n6", "Rework", "round"),
        ]
        assert [(e.source, e.target, e.arrow) for e in diagram.edges] == [
            ("n2", "n3", Arrow.FORWARD),
            ("n3", "n4", Arrow.FORWARD),
            ("n3", "n6", Arrow.FORWARD),
        ]
        assert diagram.unattached_connectors == 1
        assert drawing.shape_texts == ["Note: draft only"]

    def test_arrowheads_and_flips_give_the_direction(self):
        data = add_drawing(
            make_xlsx({"S": [["a"]]}),
            1,
            shape_xml(2, "A", 0, 0),
            shape_xml(3, "B", 3 * M, 0),
            # Drawn from B back to A: flipped horizontally, arrowhead at the end (tail), so B -> A.
            connector_xml(4, geometry=(1 * M, 250_000, 2 * M, 0), flip=' flipH="1"'),
            connector_xml(5, start=2, end=3, head=True, tail=True),
        )
        [diagram] = drawings(data)[0].diagrams
        assert [(e.source, e.target, e.arrow) for e in diagram.edges] == [
            ("n3", "n2", Arrow.FORWARD),
            ("n2", "n3", Arrow.BOTH),
        ]
        assert diagram.direction == "LR"

    def test_grouped_shapes_use_the_group_transform(self):
        group = group_xml(
            shape_xml(2, "In", 0, 0, cx=2 * M, cy=M),
            shape_xml(3, "Out", 0, 4 * M, cx=2 * M, cy=M),
            connector_xml(4, geometry=(M, M, 0, 3 * M)),
            offset=(10 * M, 10 * M),
            scale=0.5,
        )
        [diagram] = drawings(add_drawing(make_xlsx({"S": [["a"]]}), 1, group))[0].diagrams
        assert [(e.source, e.target) for e in diagram.edges] == [("n2", "n3")]

    def test_shapes_without_connectors_are_text(self):
        data = add_drawing(make_xlsx({"S": [["a"]]}), 1, shape_xml(2, "Second", 0, 2 * M), shape_xml(3, "First", 0, 0))
        drawing = drawings(data)[0]
        assert (drawing.diagrams, drawing.shape_texts) == ([], ["First", "Second"])

    def test_smartart_hierarchy(self):
        xml = b"""<dgm:dataModel xmlns:dgm="http://schemas.openxmlformats.org/drawingml/2006/diagram"
            xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><dgm:ptLst>
          <dgm:pt modelId="0" type="doc"/>
          <dgm:pt modelId="1"><dgm:t><a:p><a:r><a:t>CEO</a:t></a:r></a:p></dgm:t></dgm:pt>
          <dgm:pt modelId="2"><dgm:t><a:p><a:r><a:t>CFO</a:t></a:r></a:p></dgm:t></dgm:pt>
          <dgm:pt modelId="3" type="pres"/>
        </dgm:ptLst><dgm:cxnLst>
          <dgm:cxn modelId="10" srcId="0" destId="1" srcOrd="0"/>
          <dgm:cxn modelId="11" srcId="1" destId="2" srcOrd="0"/>
          <dgm:cxn modelId="12" type="presOf" srcId="1" destId="3"/>
        </dgm:cxnLst></dgm:dataModel>"""
        diagram = _read_smartart(fromstring(xml))
        assert [n.label for n in diagram.nodes] == ["CEO", "CFO"]
        assert [(e.source, e.target) for e in diagram.edges] == [("s1", "s2")]
        assert diagram.kind == "smartart"


# ----------------------------------------------------------------------------- the loader


class TestXlsxLoader:
    def test_sheet_parts_in_order_and_pictures_on_their_sheet(self):
        data = add_drawing(
            make_xlsx({"Flow": [["Step"], ["Review"]], "Other": [["x"]]}),
            1,
            shape_xml(2, "A", 0, 0),
            shape_xml(3, "B", 0, 2 * M),
            connector_xml(4, start=2, end=3),
        )
        items = loader().load(SourceFile("f.xlsx", data))
        assert [(type(i).__name__, i.label) for i in items] == [
            ("Segment", "sheet 'Flow'"),
            ("Segment", "sheet 'Flow' diagram 1"),
            ("Segment", "sheet 'Other'"),
        ]
        assert items[1].markdown.startswith("```mermaid\nflowchart TD\n")

    def test_picture_is_attributed_to_its_sheet(self):
        items = loader().load(SourceFile("c.xlsx", workbook_with_chart(picture=True)))
        picture = items[-1]
        assert isinstance(picture, VisualInput)
        assert (picture.label, picture.title) == ("sheet 'Sales 2025' image image1.png", "Image on Sales 2025: image1.png")

    def test_plan(self):
        plan = loader().plan(SourceFile("c.xlsx", workbook_with_chart(picture=True)))
        assert [(u.kind, u.route) for u in plan.units] == [
            (ContentKind.TABLE, Route.LOCAL),
            (ContentKind.CHART, Route.LOCAL),
            (ContentKind.PICTURE, Route.VISION),
        ]

    def test_broken_drawing_keeps_the_cells(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(add_drawing(make_xlsx({"S": [["a"]]}), 1, shape_xml(2, "A", 0, 0)))) as source:
            with zipfile.ZipFile(buffer, "w") as target:
                for name in source.namelist():
                    content = b"<not xml" if name.startswith("xl/drawings/") else source.read(name)
                    target.writestr(name, content)
        [item] = loader().load(SourceFile("b.xlsx", buffer.getvalue()))
        assert item.label == "sheet 'S'"
