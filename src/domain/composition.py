"""Business rules for turning extracted segments into the final Markdown document."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import date, datetime, time

from domain.models import ContentType, Segment

UNPROCESSABLE_NOTICE = (
    "> **Notice:** This content cannot be processed with OCR and LLM-generated content. "
    "No readable text, table, or describable visual information could be extracted."
)


def overall_content_type(segments: Sequence[Segment]) -> ContentType:
    kinds = {s.content_type for s in segments if s.content_type is not ContentType.UNPROCESSABLE}
    if not kinds:
        return ContentType.UNPROCESSABLE
    if len(kinds) == 1:
        return kinds.pop()
    return ContentType.MIXED


def _notice(reasons: Iterable[str]) -> str:
    unique = list(dict.fromkeys(r.strip() for r in reasons if r and r.strip()))
    if not unique:
        return UNPROCESSABLE_NOTICE
    return f"{UNPROCESSABLE_NOTICE}\n>\n> Reason: {'; '.join(unique)}"


def render_segment(segment: Segment) -> str:
    """Tables and text are returned as-is; diagrams and mixed content also get the
    model's explanation; unreadable content becomes the notice."""
    if segment.content_type is ContentType.UNPROCESSABLE:
        return _notice([segment.description])

    body = segment.markdown.strip()
    description = segment.description.strip()
    if segment.content_type in (ContentType.DIAGRAM, ContentType.MIXED) and description:
        explanation = f"**Description**\n\n{description}"
        body = f"{body}\n\n{explanation}" if body else explanation
    return body


def compose_markdown(segments: Sequence[Segment]) -> str:
    if overall_content_type(segments) is ContentType.UNPROCESSABLE:
        return _notice(s.description for s in segments) + "\n"

    parts = []
    for segment in segments:
        rendered = render_segment(segment)
        if segment.title:
            rendered = f"## {segment.title}\n\n{rendered}"
        parts.append(rendered)
    return "\n\n".join(parts).strip() + "\n"


def _format_cell(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        text = value.date().isoformat() if value.time() == time(0) else value.isoformat(sep=" ")
    elif isinstance(value, date):
        text = value.isoformat()
    elif isinstance(value, float) and value.is_integer():
        text = str(int(value))
    else:
        text = str(value)
    return text.strip().replace("|", "\\|").replace("\r\n", "\n").replace("\n", "<br>")


def markdown_table(rows: Iterable[Sequence[object]]) -> str:
    """Render rows as a GitHub-flavored Markdown table.

    Empty rows and empty leading/trailing columns are dropped; the first remaining
    row is the header. Returns "" when there is no data.
    """
    cells = [[_format_cell(v) for v in row] for row in rows]
    cells = [row for row in cells if any(row)]
    if not cells:
        return ""

    width = max(len(row) for row in cells)
    padded = [row + [""] * (width - len(row)) for row in cells]
    used = [i for i in range(width) if any(row[i] for row in padded)]
    first, last = used[0], used[-1] + 1
    table = [row[first:last] for row in padded]

    header, *body = table
    header = [h or f"Column {i + 1}" for i, h in enumerate(header)]
    lines = [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join("---" for _ in header) + " |",
    ]
    lines.extend("| " + " | ".join(row) + " |" for row in body)
    return "\n".join(lines)
