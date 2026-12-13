"""Output rules for charts and diagrams read from a file's own structure (no model).

Follows the formats Microsoft's Content Understanding uses for figures: charts as
Chart.js or a Markdown table (its `chartFormat` option), diagrams as Mermaid.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import Enum

from domain.composition import markdown_table


class ChartFormat(str, Enum):
    TABLE = "table"
    CHARTJS = "chartjs"


@dataclass(frozen=True)
class ChartSeries:
    name: str
    categories: tuple[str, ...]
    values: tuple[float | None, ...]


@dataclass(frozen=True)
class ChartData:
    chart_type: str  # "column", "bar", "line", "pie", "doughnut", "area", "scatter", "radar", ...
    title: str
    series: tuple[ChartSeries, ...]
    source: str = ""  # where the data lives, e.g. "Sales!$B$2:$B$5"


class Arrow(str, Enum):
    FORWARD = "forward"  # source --> target
    BACKWARD = "backward"  # source <-- target
    BOTH = "both"
    NONE = "none"


@dataclass(frozen=True)
class DiagramNode:
    id: str
    label: str
    shape: str = "rect"  # rect, round, stadium, circle, diamond, parallelogram, cylinder


@dataclass(frozen=True)
class DiagramEdge:
    source: str
    target: str
    arrow: Arrow = Arrow.FORWARD
    label: str = ""


@dataclass(frozen=True)
class Diagram:
    nodes: tuple[DiagramNode, ...]
    edges: tuple[DiagramEdge, ...]
    direction: str = "TD"  # Mermaid flowchart direction: TD (top-down) or LR (left-right)
    unattached_connectors: int = 0  # lines whose ends touch no shape
    kind: str = "flowchart"  # "flowchart" (shapes and connectors) or "smartart" (a hierarchy)


def _number(value: float | None) -> str:
    if value is None:
        return ""
    if float(value).is_integer():
        return str(int(value))
    return repr(float(value))


def render_chart(chart: ChartData, chart_format: ChartFormat = ChartFormat.TABLE) -> str:
    if chart_format is ChartFormat.CHARTJS:
        return f"```chartjs\n{json.dumps(chartjs_config(chart), ensure_ascii=False, indent=2)}\n```"
    return chart_table(chart)


def chart_table(chart: ChartData) -> str:
    """One table when every series shares the same categories, else one table per series."""
    if not chart.series:
        return ""
    shared = all(s.categories == chart.series[0].categories for s in chart.series)
    if shared:
        categories = chart.series[0].categories
        length = max(len(categories), *(len(s.values) for s in chart.series))
        header = ["Category", *(s.name or f"Series {i + 1}" for i, s in enumerate(chart.series))]
        rows = [
            [
                categories[i] if i < len(categories) else str(i + 1),
                *(_number(s.values[i]) if i < len(s.values) else "" for s in chart.series),
            ]
            for i in range(length)
        ]
        return markdown_table([header, *rows])

    tables = []
    for i, series in enumerate(chart.series):
        name = series.name or f"Series {i + 1}"
        rows = [
            [series.categories[j] if j < len(series.categories) else str(j + 1), _number(v)]
            for j, v in enumerate(series.values)
        ]
        tables.append(f"**{name}**\n\n" + markdown_table([["Category", name], *rows]))
    return "\n\n".join(tables)


_CHARTJS_TYPES = {
    "column": "bar",
    "bar": "bar",
    "line": "line",
    "area": "line",
    "pie": "pie",
    "doughnut": "doughnut",
    "radar": "radar",
    "scatter": "scatter",
    "bubble": "bubble",
}


def chartjs_config(chart: ChartData) -> dict:
    chart_type = _CHARTJS_TYPES.get(chart.chart_type, "bar")
    config: dict = {"type": chart_type, "data": {}, "options": {}}
    if chart_type not in ("scatter", "bubble"):
        config["data"]["labels"] = list(chart.series[0].categories) if chart.series else []
    config["data"]["datasets"] = []
    if chart_type in ("scatter", "bubble"):
        for series in chart.series:
            points = []
            for x, y in zip(series.categories, series.values):
                try:
                    points.append({"x": _json_number(float(x)), "y": _json_number(y)})
                except ValueError:
                    points.append({"x": x, "y": _json_number(y)})
            config["data"]["datasets"].append({"label": series.name, "data": points})
    else:
        for series in chart.series:
            dataset: dict = {"label": series.name, "data": [_json_number(v) for v in series.values]}
            if chart.chart_type == "area":
                dataset["fill"] = True
            config["data"]["datasets"].append(dataset)
    if chart.chart_type == "bar":
        config["options"]["indexAxis"] = "y"
    if chart.title:
        config["options"]["plugins"] = {"title": {"display": True, "text": chart.title}}
    return config


def _json_number(value: float | None) -> float | int | None:
    return int(value) if value is not None and float(value).is_integer() else value


def describe_chart(chart: ChartData) -> str:
    kind = chart.chart_type.replace("_", " ")
    title = f" '{chart.title}'" if chart.title else ""
    points = max((len(s.values) for s in chart.series), default=0)
    series = "1 series" if len(chart.series) == 1 else f"{len(chart.series)} series"
    each = "" if len(chart.series) == 1 else " each"
    text = (
        f"{kind.capitalize()} chart{title} with {series} of {points} data points{each}, "
        "read from the workbook's chart definition"
    )
    if chart.source:
        text += f" (data: {chart.source})"
    return text + "."


_MERMAID_SHAPES = {
    "rect": ('["', '"]'),
    "round": ('("', '")'),
    "stadium": ('(["', '"])'),
    "circle": ('(("', '"))'),
    "diamond": ('{"', '"}'),
    "parallelogram": ('[/"', '"/]'),
    "cylinder": ('[("', '")]'),
}

_MERMAID_ARROWS = {Arrow.FORWARD: "-->", Arrow.BOTH: "<-->", Arrow.NONE: "---"}


def _mermaid_text(text: str) -> str:
    return text.replace('"', "#quot;").replace("\r\n", "\n").replace("\n", "<br>").strip() or " "


def render_mermaid(diagram: Diagram) -> str:
    lines = [f"flowchart {diagram.direction}"]
    for node in diagram.nodes:
        opening, closing = _MERMAID_SHAPES.get(node.shape, _MERMAID_SHAPES["rect"])
        lines.append(f"    {node.id}{opening}{_mermaid_text(node.label)}{closing}")
    for edge in diagram.edges:
        source, target, arrow = edge.source, edge.target, edge.arrow
        if arrow is Arrow.BACKWARD:  # Mermaid has no left arrow: flip the edge instead
            source, target, arrow = target, source, Arrow.FORWARD
        link = _MERMAID_ARROWS[arrow]
        label = f'|"{_mermaid_text(edge.label)}"|' if edge.label else ""
        lines.append(f"    {source} {link}{label} {target}")
    return "```mermaid\n" + "\n".join(lines) + "\n```"


def describe_diagram(diagram: Diagram) -> str:
    if diagram.kind == "smartart":
        text = (
            f"SmartArt graphic with {len(diagram.nodes)} items; the hierarchy is read from the "
            "workbook's SmartArt data, parent to child."
        )
    else:
        text = (
            f"Diagram drawn with {len(diagram.nodes)} shapes and {len(diagram.edges)} connectors; "
            "the connections are read from the workbook's drawing, not inferred from an image."
        )
    if diagram.unattached_connectors:
        text += f" {diagram.unattached_connectors} line(s) are not attached to any shape and are left out."
    return text
