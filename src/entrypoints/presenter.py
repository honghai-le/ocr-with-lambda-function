from __future__ import annotations

from typing import Any

from domain.composition import render_segment
from domain.models import OcrResult
from domain.routing import DocumentPlan, Route


def result_status(result: OcrResult) -> str:
    return "ok" if result.is_processable else "unprocessable"


def result_models(result: OcrResult) -> list[str]:
    """Models that produced the content, e.g. ["aws-textract", "claude-opus-5-5"]."""
    return sorted({s.model for s in result.segments if s.model})


def result_to_dict(result: OcrResult) -> dict[str, Any]:
    """JSON result. `segments` are the document's parts in order (a sheet, a PDF page
    range, an image), each with its own Markdown: a natural unit for RAG chunking."""
    return {
        "status": result_status(result),
        "filename": result.filename,
        "file_type": result.file_type.value,
        "content_type": result.content_type.value,
        "markdown": result.markdown,
        "models": result_models(result),
        "usage": {
            "input_tokens": result.usage.input_tokens,
            "output_tokens": result.usage.output_tokens,
        },
        "segments": [
            {
                "label": s.label,
                "title": s.title,
                "content_type": s.content_type.value,
                "model": s.model,
                "markdown": render_segment(s),
            }
            for s in result.segments
        ],
    }


def plan_to_dict(plan: DocumentPlan) -> dict[str, Any]:
    return {
        "filename": plan.filename,
        "file_type": plan.file_type.value,
        "summary": {route.value: plan.count(route) for route in Route},
        "vision_inputs": plan.vision_units,
        "units": [
            {
                "label": unit.label,
                "kind": unit.kind.value,
                "route": unit.route.value,
                "reason": unit.reason,
                "page": unit.page,
                "figures": [[round(v, 1) for v in box] for box in unit.figures],
            }
            for unit in plan.units
        ],
    }


def plan_to_text(plan: DocumentPlan) -> str:
    """A readable table: one row per page, sheet, chart, diagram or picture."""
    rows = [("part", "kind", "route", "why")] + [
        (unit.label, unit.kind.value, unit.route.value, unit.reason) for unit in plan.units
    ]
    widths = [max(len(row[i]) for row in rows) for i in range(3)]
    lines = [f"{plan.filename} ({plan.file_type.value})", ""]
    for i, row in enumerate(rows):
        lines.append("  ".join(cell.ljust(widths[c]) for c, cell in enumerate(row[:3])) + "  " + row[3])
        if i == 0:
            lines.append("  ".join("-" * w for w in widths) + "  " + "-" * 3)
    total = len(plan.units)
    counts = ", ".join(f"{plan.count(route)} {route.value}" for route in Route if plan.count(route))
    lines += ["", f"{total} part(s): {counts}. Claude would read {plan.vision_units} input(s)."]
    return "\n".join(lines)
