from __future__ import annotations

from typing import Any

from domain.composition import render_segment
from domain.models import OcrResult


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
