"""Build a small labelled evaluation set whose ground truth is known by construction.

    python scripts/make_eval_example.py eval/example

Writes report.pdf (10 pages, every kind), flows.xlsx (table, chart, flowchart),
their expected Markdown and manifest.json. The files are synthetic, so the expected
output is exact; use the set to try the evaluator, then label your own documents
the same way (see src/evaluation/README.md).
"""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from openpyxl import Workbook  # noqa: E402
from openpyxl.chart import BarChart, Reference  # noqa: E402

from tests.factories import (  # noqa: E402
    PdfPageSpec,
    add_drawing,
    connector_xml,
    make_rich_pdf,
    prose_lines,
    shape_xml,
)

PROSE = prose_lines(18)
CHART = [("Q1", 120), ("Q2", 80), ("Q3", 150), ("Q4", 110)]
TABLE = [("Item", "Qty", "Price"), ("Paper", "12", "4.50"), ("Toner", "2", "61.00"), ("Stapler", "1", "9.90")]
FLOW = ["Receive order", "Check stock", "Ship parcel"]
LEFT = [
    "Sales grew in all four regions",
    "this year, led by the north and",
    "the new online shop in spring.",
    "Costs rose more slowly than",
    "sales, so the margin improved.",
    "",
    "The team opened two offices",
    "and hired forty new people",
    "for support and logistics.",
]
RIGHT = [
    "Next year the board plans to",
    "invest in the warehouse and in",
    "faster delivery for customers",
    "in the south, where orders grew",
    "the most during the last year.",
    "",
    "The budget for the plan was",
    "approved at the annual meeting",
    "held in the first week of May.",
]
RATES = [("Region", "Days", "Cost"), ("North", "2", "4.90"), ("South", "3", "6.50"), ("West", "5", "8.00")]


def report_pdf() -> bytes:
    chart = PdfPageSpec(
        texts=[(72, 740, "Revenue by quarter")]
        + [(110 + i * 110, 150, label) for i, (label, _) in enumerate(CHART)]
        + [(110 + i * 110, 180 + value * 2 + 8, str(value)) for i, (_, value) in enumerate(CHART)],
        rects=[(100 + i * 110, 180, 60, value * 2) for i, (_, value) in enumerate(CHART)],
        lines=[(90, 180, 560, 180), (90, 180, 90, 520)],
    )
    table = PdfPageSpec(
        texts=[(72, 740, "Office supplies")]
        + [(72 + c * 180, 700 - r * 18, cell) for r, row in enumerate(TABLE) for c, cell in enumerate(row)]
    )
    boxes = [(72 + i * 180, 600, 140, 40) for i in range(len(FLOW))]
    flow = PdfPageSpec(
        texts=[(72, 740, "Order process")] + [(x + 10, y + 15, label) for (x, y, _, _), label in zip(boxes, FLOW)],
        rects=boxes,
        lines=[line for (x, y, w, h) in boxes[:-1] for line in _arrow(x + w, y + h / 2, x + 180, y + h / 2)],
    )
    columns = PdfPageSpec(
        texts=[(72, 740, "Annual review")]
        + [(x, 700 - i * 14, line) for x, side in ((72, LEFT), (320, RIGHT)) for i, line in enumerate(side) if line]
    )
    edges, tops = (72, 220, 320, 420), [700 - r * 24 for r in range(len(RATES) + 1)]
    rates = PdfPageSpec(
        texts=[(72, 740, "Shipping rates")]
        + [(x + 6, top - 16, cell) for row, top in zip(RATES, tops) for x, cell in zip(edges, row)],
        lines=[(edges[0], y, edges[-1], y) for y in tops] + [(x, tops[-1], x, tops[0]) for x in edges],
    )
    return make_rich_pdf(
        [
            PdfPageSpec(texts=PROSE),  # 1 text
            PdfPageSpec(images=[(0, 0, 612, 792)]),  # 2 scanned
            PdfPageSpec(),  # 3 blank
            PdfPageSpec(texts=PROSE[:8], images=[(150, 150, 300, 220)]),  # 4 text with a photo
            chart,  # 5 chart drawn with vectors
            table,  # 6 table laid out in columns, no lines
            flow,  # 7 flowchart drawn with vectors
            PdfPageSpec(images=[(0, 0, 612, 792)], invisible_texts=[(72, 700, "Scanned contract page")]),  # 8
            columns,  # 9 text in two columns
            rates,  # 10 table with ruling lines
        ]
    )


def _arrow(x1: float, y1: float, x2: float, y2: float) -> list[tuple[float, float, float, float]]:
    return [(x1, y1, x2, y2), (x2 - 8, y2 + 5, x2, y2), (x2 - 8, y2 - 5, x2, y2)]


def report_gold() -> str:
    prose = "\n".join(text for _, _, text in PROSE)
    photo_text = "\n".join(text for _, _, text in PROSE[:8])
    chart = "\n".join(f"| {q} | {v} |" for q, v in CHART)
    table = "\n".join(f"| {' | '.join(row)} |" for row in TABLE[1:])
    edges = "\n".join(f"    s{i} --> s{i + 1}" for i in range(len(FLOW) - 1))
    nodes = "\n".join(f'    s{i}["{label}"]' for i, label in enumerate(FLOW))
    left, right = ("\n".join(side) for side in (LEFT, RIGHT))
    rates = "\n".join(f"| {' | '.join(row)} |" for row in RATES[1:])
    return f"""{prose}

{photo_text}

Revenue by quarter

| Quarter | Revenue |
| --- | --- |
{chart}

Office supplies

| {' | '.join(TABLE[0])} |
| --- | --- | --- |
{table}

Order process

```mermaid
flowchart LR
{nodes}
{edges}
```

Scanned contract page

Annual review

{left}

{right}

Shipping rates

| {' | '.join(RATES[0])} |
| --- | --- | --- |
{rates}
"""


def flows_xlsx() -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Orders"
    for row in [("Quarter", "Orders"), *CHART]:
        sheet.append(row)
    chart = BarChart()
    chart.title = "Orders by quarter"
    chart.add_data(Reference(sheet, min_col=2, min_row=1, max_row=len(CHART) + 1), titles_from_data=True)
    chart.set_categories(Reference(sheet, min_col=1, min_row=2, max_row=len(CHART) + 1))
    sheet.add_chart(chart, "D2")
    buffer = io.BytesIO()
    workbook.save(buffer)
    m = 1_000_000
    return add_drawing(
        buffer.getvalue(),
        1,
        *(shape_xml(10 + i, label, i * 2 * m, 6 * m) for i, label in enumerate(FLOW)),
        connector_xml(20, start=10, end=11),
        connector_xml(21, start=11, end=12),
    )


def flows_gold() -> str:
    rows = "\n".join(f"| {q} | {v} |" for q, v in CHART)
    nodes = "\n".join(f'    s{i}["{label}"]' for i, label in enumerate(FLOW))
    edges = "\n".join(f"    s{i} --> s{i + 1}" for i in range(len(FLOW) - 1))
    return f"""## Sheet: Orders

| Quarter | Orders |
| --- | --- |
{rows}

## Chart: Orders by quarter (Orders)

| Category | Orders |
| --- | --- |
{rows}

## Diagram 1 (Orders)

```mermaid
flowchart LR
{nodes}
{edges}
```
"""


def main(target: Path) -> None:
    (target / "files").mkdir(parents=True, exist_ok=True)
    (target / "gold").mkdir(parents=True, exist_ok=True)
    (target / "files" / "report.pdf").write_bytes(report_pdf())
    (target / "files" / "flows.xlsx").write_bytes(flows_xlsx())
    (target / "gold" / "report.md").write_text(report_gold(), encoding="utf-8")
    (target / "gold" / "flows.md").write_text(flows_gold(), encoding="utf-8")
    manifest = {
        "documents": [
            {
                "file": "files/report.pdf",
                "pages": {
                    "1": "text",
                    "2": "scanned",
                    "3": "blank",
                    "4": "text_with_images",
                    "5": "chart",
                    "6": "table",
                    "7": "diagram",
                    "8": "scanned",
                    "9": "columns",
                    "10": "table",
                },
                "gold": "gold/report.md",
            },
            {"file": "files/flows.xlsx", "gold": "gold/flows.md"},
        ]
    }
    (target / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"Wrote the example set to {target}")


if __name__ == "__main__":
    main(Path(sys.argv[1] if len(sys.argv) > 1 else "eval/example"))
