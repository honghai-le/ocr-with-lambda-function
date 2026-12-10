from __future__ import annotations

from typing import Any

from domain.models import OcrResult


def result_status(result: OcrResult) -> str:
    return "ok" if result.is_processable else "unprocessable"


def result_to_dict(result: OcrResult) -> dict[str, Any]:
    return {
        "status": result_status(result),
        "filename": result.filename,
        "file_type": result.file_type.value,
        "content_type": result.content_type.value,
        "markdown": result.markdown,
        "models": sorted({s.model for s in result.segments if s.model}),
        "usage": {
            "input_tokens": result.usage.input_tokens,
            "output_tokens": result.usage.output_tokens,
        },
        "segments": [
            {"label": s.label, "content_type": s.content_type.value, "model": s.model}
            for s in result.segments
        ],
    }
