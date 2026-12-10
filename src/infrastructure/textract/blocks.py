"""Convert a Textract AnalyzeDocument response (one page) into Markdown."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from domain.composition import markdown_table

Block = Mapping[str, Any]


@dataclass(frozen=True)
class TextractPage:
    markdown: str
    has_table: bool
    has_text: bool


def blocks_to_markdown(blocks: Sequence[Block]) -> TextractPage:
    """Lines in Textract's reading order, with each table rendered as a Markdown table
    where its first line appears. Lines inside tables are not repeated as text."""
    by_id = {block["Id"]: block for block in blocks}
    tables: dict[str, str] = {}
    table_of_word: dict[str, str] = {}
    for block in blocks:
        if block["BlockType"] != "TABLE":
            continue
        cells = [cell for cell in _children(block, by_id) if cell["BlockType"] == "CELL"]
        tables[block["Id"]] = markdown_table(_table_rows(cells, by_id))
        for cell in cells:
            for word_id in _child_ids(cell):
                table_of_word[word_id] = block["Id"]

    parts: list[str] = []
    lines: list[str] = []
    emitted: set[str] = set()

    def flush_lines() -> None:
        if lines:
            parts.append("\n".join(lines))
            lines.clear()

    has_text = False
    for block in blocks:
        if block["BlockType"] != "LINE":
            continue
        table_id = next((table_of_word[w] for w in _child_ids(block) if w in table_of_word), None)
        if table_id is None:
            text = str(block.get("Text", "")).strip()
            if text:
                lines.append(text)
                has_text = True
        elif table_id not in emitted:
            emitted.add(table_id)
            flush_lines()
            if tables[table_id]:
                parts.append(tables[table_id])
    flush_lines()
    # Tables without any line (e.g. only checkboxes) go at the end.
    parts.extend(markdown for table_id, markdown in tables.items() if table_id not in emitted and markdown)

    return TextractPage("\n\n".join(parts), has_table=any(tables.values()), has_text=has_text)


def _table_rows(cells: Sequence[Block], by_id: Mapping[str, Block]) -> list[list[str]]:
    if not cells:
        return []
    rows = max(int(cell.get("RowIndex", 1)) for cell in cells)
    columns = max(int(cell.get("ColumnIndex", 1)) for cell in cells)
    grid = [[""] * columns for _ in range(rows)]
    for cell in cells:
        grid[int(cell.get("RowIndex", 1)) - 1][int(cell.get("ColumnIndex", 1)) - 1] = _cell_text(cell, by_id)
    return grid


def _cell_text(cell: Block, by_id: Mapping[str, Block]) -> str:
    words = []
    for child in _children(cell, by_id):
        if child["BlockType"] == "WORD":
            words.append(str(child.get("Text", "")))
        elif child["BlockType"] == "SELECTION_ELEMENT":
            words.append("[x]" if child.get("SelectionStatus") == "SELECTED" else "[ ]")
    return " ".join(w for w in words if w)


def _child_ids(block: Block) -> Iterator[str]:
    for relationship in block.get("Relationships") or ():
        if relationship.get("Type") == "CHILD":
            yield from relationship.get("Ids", ())


def _children(block: Block, by_id: Mapping[str, Block]) -> Iterator[Block]:
    return (by_id[child_id] for child_id in _child_ids(block) if child_id in by_id)
