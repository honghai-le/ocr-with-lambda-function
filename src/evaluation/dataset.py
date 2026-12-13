"""The labelled evaluation set: files, the kind of each page, and the expected Markdown.

    {
      "documents": [
        {
          "file": "files/annual-report.pdf",
          "pages": {"1": "text", "2-3": "scanned", "4": "chart", "5": "text_with_images"},
          "gold": "gold/annual-report.md"
        },
        {"file": "files/flows.xlsx", "gold": "gold/flows.md"}
      ]
    }

Paths are relative to the manifest. "pages" feeds the routing evaluation (free);
"gold" feeds the output evaluation. A document may have either or both.
Page kinds are ContentKind values; see src/evaluation/README.md for how to label.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from domain.routing import ContentKind


@dataclass(frozen=True)
class GoldDocument:
    file: Path
    pages: dict[int, ContentKind] = field(default_factory=dict)
    gold: Path | None = None

    @property
    def name(self) -> str:
        return self.file.name


def load_manifest(path: Path) -> list[GoldDocument]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    base = path.parent
    documents = []
    for number, entry in enumerate(raw.get("documents", []), start=1):
        if "file" not in entry:
            raise ValueError(f"Document {number} in {path} has no 'file'.")
        documents.append(
            GoldDocument(
                file=base / entry["file"],
                pages=_pages(entry.get("pages", {}), where=f"{entry['file']}"),
                gold=base / entry["gold"] if entry.get("gold") else None,
            )
        )
    return documents


def _pages(raw: dict[str, str], *, where: str) -> dict[int, ContentKind]:
    pages: dict[int, ContentKind] = {}
    for key, value in raw.items():
        try:
            kind = ContentKind(value)
        except ValueError as exc:
            allowed = ", ".join(k.value for k in ContentKind if k is not ContentKind.UNCLASSIFIED)
            raise ValueError(f"{where}: page {key} has kind '{value}'; use one of: {allowed}.") from exc
        first, _, last = str(key).partition("-")
        for page in range(int(first), int(last or first) + 1):
            pages[page] = kind
    return pages
