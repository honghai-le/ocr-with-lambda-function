"""Evaluate content routing and the OCR output. See src/evaluation/README.md.

Routing against labelled pages (free, no model call):

    PYTHONPATH=src python -m evaluation.cli routing eval/manifest.json

Output against expected Markdown (calls Claude for documents without a saved output;
saved outputs are re-scored for free):

    PYTHONPATH=src python -m evaluation.cli ocr eval/manifest.json --outputs eval/outputs

Checks that need no labels at all (calls Claude on a few pages):

    PYTHONPATH=src python -m evaluation.cli crosscheck file.pdf --pages 3 --repeat 2
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from domain.models import SourceFile
from domain.routing import Route, decide_page
from entrypoints.bootstrap import Container
from evaluation.dataset import GoldDocument, load_manifest
from evaluation.metrics import (
    F1,
    GraphScore,
    RoutingCase,
    RoutingScore,
    TableScore,
    TextScore,
    graph_score,
    number_score,
    content_only,
    structural_issues,
    table_score,
    text_score,
)
from infrastructure.config import Settings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)

    routing = commands.add_parser("routing", help="score page routing against labelled pages (free)")
    routing.add_argument("manifest", type=Path)
    routing.add_argument("--json", action="store_true")

    ocr = commands.add_parser("ocr", help="score the Markdown output against expected Markdown")
    ocr.add_argument("manifest", type=Path)
    ocr.add_argument("--outputs", type=Path, help="folder of saved outputs: read if present, written if not")
    ocr.add_argument("--model", choices=["opus", "sonnet"], help="overrides OCR_MODEL")
    ocr.add_argument("--routing", choices=["auto", "off"], help="overrides CONTENT_ROUTING")
    ocr.add_argument("--json", action="store_true")

    cross = commands.add_parser("crosscheck", help="checks without labels: text layer and repeat agreement")
    cross.add_argument("file", type=Path)
    cross.add_argument("--pages", type=int, default=3, help="pages per check (each costs one Claude call)")
    cross.add_argument("--repeat", type=int, default=0, help="also read this many vision pages twice")
    cross.add_argument("--model", choices=["opus", "sonnet"], help="overrides OCR_MODEL")
    cross.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    sys.stdout.reconfigure(encoding="utf-8")

    env = dict(os.environ)
    if getattr(args, "model", None):
        env["OCR_MODEL"] = args.model
    if getattr(args, "routing", None):
        env["CONTENT_ROUTING"] = args.routing
    container = Container(Settings.from_env(env))

    if args.command == "routing":
        report = evaluate_routing(container, load_manifest(args.manifest))
    elif args.command == "ocr":
        report = evaluate_outputs(container, load_manifest(args.manifest), args.outputs)
    else:
        report = crosscheck(container, args.file, pages=args.pages, repeat=args.repeat)
    print(json.dumps(report.as_dict(), ensure_ascii=False, indent=2) if args.json else report.as_text())
    return 0


# ----------------------------------------------------------------------------- routing


@dataclass
class RoutingReport:
    score: RoutingScore

    def as_dict(self) -> dict:
        s = self.score
        return {
            "pages": len(s.cases),
            "accuracy": s.accuracy,
            "under_routing": s.under_routing,
            "over_routing": s.over_routing,
            "vision_share": s.vision_share,
            "recall_by_kind": s.recall_by_kind(),
            "confusion": {k: dict(v) for k, v in s.confusion().items()},
            "errors": [
                {
                    "document": c.document,
                    "page": c.predicted.page,
                    "expected": c.expected.value,
                    "needs": c.required.value,
                    "predicted": c.predicted.kind.value,
                    "route": c.predicted.route.value,
                    "outcome": c.outcome,
                    "reason": c.predicted.reason,
                }
                for c in s.cases
                if c.outcome != "correct"
            ],
        }

    def as_text(self) -> str:
        data = self.as_dict()
        lines = [
            f"Routing on {data['pages']} labelled page(s)",
            "",
            f"  correct route    {data['accuracy']:7.1%}",
            f"  under-routed     {data['under_routing']:7.1%}   content can be lost: target 0",
            f"  over-routed      {data['over_routing']:7.1%}   sent to Claude without need: costs money",
            f"  reach Claude     {data['vision_share']:7.1%}   whole page or its figures",
            "",
            "Recall by expected kind (got at least the route it needs):",
        ]
        lines += [f"  {kind:<18} {value:6.1%}" for kind, value in data["recall_by_kind"].items()]
        lines += ["", "Confusion (expected kind -> predicted kinds):"]
        lines += [
            f"  {kind:<18} " + ", ".join(f"{p} {n}" for p, n in sorted(counts.items()))
            for kind, counts in data["confusion"].items()
        ]
        errors = sorted(data["errors"], key=lambda e: e["outcome"] != "under")
        if errors:
            lines += ["", "Misrouted pages (under-routed first):"]
            lines += [
                f"  [{e['outcome']}] {e['document']} page {e['page']}: expected {e['expected']} "
                f"(needs {e['needs']}), got {e['predicted']} -> {e['route']}; {e['reason']}"
                for e in errors
            ]
        return "\n".join(lines)


def evaluate_routing(container: Container, documents: Sequence[GoldDocument]) -> RoutingReport:
    cases: list[RoutingCase] = []
    for document in documents:
        if not document.pages:
            continue
        plan = container.plan_file.execute(SourceFile(document.name, document.file.read_bytes()))
        by_page = {unit.page: unit for unit in plan.units if unit.page is not None}
        for page, kind in sorted(document.pages.items()):
            if page not in by_page:
                raise ValueError(f"{document.name} has no page {page}.")
            cases.append(RoutingCase(document.name, kind, by_page[page]))
    return RoutingReport(RoutingScore(tuple(cases)))


# ----------------------------------------------------------------------------- output


@dataclass(frozen=True)
class OutputScore:
    document: str
    text: TextScore
    numbers: F1
    tables: TableScore
    graph: GraphScore
    issues: tuple[str, ...]
    input_tokens: int | None = None
    output_tokens: int | None = None

    def as_dict(self) -> dict:
        return {
            "document": self.document,
            "cer": self.text.cer,
            "wer": self.text.wer,
            "word_f1": self.text.words.f1,
            "number_f1": self.numbers.f1,
            "numbers": [self.numbers.matched, self.numbers.expected, self.numbers.produced],
            "tables": [self.tables.tables_expected, self.tables.tables_produced],
            "table_cell_f1": self.tables.cells.f1,
            "table_row_f1": self.tables.rows.f1,
            "diagram_node_f1": self.graph.nodes.f1,
            "diagram_edge_f1": self.graph.edges.f1,
            "edges": [self.graph.edges.matched, self.graph.edges.expected, self.graph.edges.produced],
            "issues": list(self.issues),
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
        }


@dataclass
class OutputReport:
    scores: list[OutputScore]

    def as_dict(self) -> dict:
        def total(attr: str, part: str) -> F1:
            result = F1(0, 0, 0)
            for score in self.scores:
                result = result + getattr(getattr(score, attr), part) if part else result + getattr(score, attr)
            return result

        count = len(self.scores) or 1
        return {
            "documents": [s.as_dict() for s in self.scores],
            "overall": {
                "mean_cer": sum(s.text.cer for s in self.scores) / count,
                "mean_wer": sum(s.text.wer for s in self.scores) / count,
                "word_f1": total("text", "words").f1,
                "number_f1": total("numbers", "").f1,
                "table_cell_f1": total("tables", "cells").f1,
                "table_row_f1": total("tables", "rows").f1,
                "diagram_node_f1": total("graph", "nodes").f1,
                "diagram_edge_f1": total("graph", "edges").f1,
            },
        }

    def as_text(self) -> str:
        data = self.as_dict()
        header = f"{'document':<28} {'CER':>6} {'WER':>6} {'words':>6} {'numbers':>8} {'cells':>6} {'rows':>6} {'edges':>6}"
        lines = [header, "-" * len(header)]
        for d in data["documents"]:
            edges = f"{d['diagram_edge_f1']:6.1%}" if d["edges"][1] or d["edges"][2] else f"{'-':>6}"
            cells = f"{d['table_cell_f1']:6.1%}" if any(d["tables"]) else f"{'-':>6}"
            rows = f"{d['table_row_f1']:6.1%}" if any(d["tables"]) else f"{'-':>6}"
            lines.append(
                f"{d['document'][:28]:<28} {d['cer']:6.1%} {d['wer']:6.1%} {d['word_f1']:6.1%} "
                f"{d['number_f1']:8.1%} {cells} {rows} {edges}"
            )
        o = data["overall"]
        lines += [
            "-" * len(header),
            f"{'overall':<28} {o['mean_cer']:6.1%} {o['mean_wer']:6.1%} {o['word_f1']:6.1%} "
            f"{o['number_f1']:8.1%} {o['table_cell_f1']:6.1%} {o['table_row_f1']:6.1%} {o['diagram_edge_f1']:6.1%}",
            "",
            "CER/WER: lower is better (edits per reference character/word). The rest: F1, higher is better.",
            "Text and numbers are scored without **Description** paragraphs and code blocks.",
        ]
        flagged = [(d["document"], issue) for d in data["documents"] for issue in d["issues"]]
        if flagged:
            lines += ["", "Structural issues:"] + [f"  {doc}: {issue}" for doc, issue in flagged]
        return "\n".join(lines)


def score_output(document: str, expected: str, output: str, *, usage: tuple[int, int] | None = None) -> OutputScore:
    return OutputScore(
        document=document,
        text=text_score(content_only(expected), content_only(output)),
        numbers=number_score(content_only(expected), content_only(output)),
        tables=table_score(expected, output),
        graph=graph_score(expected, output),
        issues=tuple(structural_issues(output)),
        input_tokens=usage[0] if usage else None,
        output_tokens=usage[1] if usage else None,
    )


def evaluate_outputs(container: Container, documents: Sequence[GoldDocument], outputs: Path | None) -> OutputReport:
    scores = []
    for document in documents:
        if document.gold is None:
            continue
        expected = document.gold.read_text(encoding="utf-8")
        saved = outputs / f"{document.file.stem}.md" if outputs else None
        usage = None
        if saved is not None and saved.exists():
            output = saved.read_text(encoding="utf-8")
        else:
            result = container.process_file.execute(SourceFile(document.name, document.file.read_bytes()))
            output, usage = result.markdown, (result.usage.input_tokens, result.usage.output_tokens)
            if saved is not None:
                saved.parent.mkdir(parents=True, exist_ok=True)
                saved.write_text(output, encoding="utf-8")
        scores.append(score_output(document.name, expected, output, usage=usage))
    return OutputReport(scores)


# ----------------------------------------------------------------------------- crosscheck


@dataclass
class CrosscheckReport:
    file: str
    text_layer: list[tuple[int, TextScore, F1]]  # page, Claude vs the PDF's own text, numbers
    repeats: list[tuple[int, str, TextScore, F1, GraphScore]]  # page, kind, run 1 vs run 2

    def as_dict(self) -> dict:
        return {
            "file": self.file,
            "text_layer": [
                {"page": p, "cer": t.cer, "wer": t.wer, "word_f1": t.words.f1, "number_f1": n.f1}
                for p, t, n in self.text_layer
            ],
            "repeats": [
                {
                    "page": p,
                    "kind": kind,
                    "cer_between_runs": t.cer,
                    "word_f1": t.words.f1,
                    "number_f1": n.f1,
                    "edge_f1": g.edges.f1 if g.edges.expected or g.edges.produced else None,
                }
                for p, kind, t, n, g in self.repeats
            ],
        }

    def as_text(self) -> str:
        lines = [f"Crosscheck of {self.file}", ""]
        if self.text_layer:
            lines += [
                "Claude against the PDF's own text layer (born-digital pages: free ground truth)",
                f"  {'page':>4} {'CER':>6} {'WER':>6} {'words':>6} {'numbers':>8}",
            ]
            lines += [
                f"  {p:>4} {t.cer:6.1%} {t.wer:6.1%} {t.words.f1:6.1%} {n.f1:8.1%}" for p, t, n in self.text_layer
            ]
            lines += ["  CER also counts reading-order differences; word F1 does not.", ""]
        else:
            lines += ["No born-digital text page to compare against.", ""]
        if self.repeats:
            lines += [
                "Two reads of the same page (agreement; low agreement = unstable, send to review)",
                f"  {'page':>4} {'kind':<16} {'CER':>6} {'words':>6} {'numbers':>8} {'edges':>6}",
            ]
            for p, kind, t, n, g in self.repeats:
                edges = f"{g.edges.f1:6.1%}" if g.edges.expected or g.edges.produced else f"{'-':>6}"
                lines.append(f"  {p:>4} {kind:<16} {t.cer:6.1%} {t.words.f1:6.1%} {n.f1:8.1%} {edges}")
        return "\n".join(lines)


def crosscheck(container: Container, path: Path, *, pages: int, repeat: int) -> CrosscheckReport:
    from infrastructure.loaders.pdf_loader import PdfLoader
    from infrastructure.loaders.pdf_profiler import ProfiledPdf

    data = path.read_bytes()
    s = container.settings
    single_pages = PdfLoader(pages_per_chunk=1, max_chunk_bytes=s.pdf_max_chunk_bytes, max_pages=s.max_pages)
    reader = single_pages.open(data)
    model = container.vision_model

    def read(index: int) -> str:
        [visual] = single_pages.visuals_for_pages(reader, index, index + 1)[:1]
        return model.extract(visual).markdown

    with ProfiledPdf(data) as pdf:
        decisions = [(i, decide_page(pdf.profile(i))) for i in range(len(pdf))]
        text_pages = _spread([i for i, unit in decisions if unit.route is Route.LOCAL], pages)
        vision_pages = _spread([i for i, unit in decisions if unit.route is Route.VISION], repeat)
        references = {i: pdf.text(i) for i in text_pages}
    kinds = {i: unit.kind.value for i, unit in decisions}

    calls = len(text_pages) + 2 * len(vision_pages)
    print(f"Sending {calls} page read(s) to {model.model_id}...", file=sys.stderr)
    text_layer = []
    for index in text_pages:
        output = content_only(read(index))
        text_layer.append((index + 1, text_score(references[index], output), number_score(references[index], output)))
    repeats = []
    for index in vision_pages:
        first, second = read(index), read(index)
        repeats.append(
            (
                index + 1,
                kinds[index],
                text_score(content_only(first), content_only(second)),
                number_score(content_only(first), content_only(second)),
                graph_score(first, second),
            )
        )
    return CrosscheckReport(path.name, text_layer, repeats)


def _spread(items: list[int], count: int) -> list[int]:
    """Up to `count` items spread evenly over the list (first, middle, last...)."""
    if count <= 0 or not items:
        return []
    if len(items) <= count:
        return items
    step = (len(items) - 1) / max(1, count - 1)
    return sorted({items[round(i * step)] for i in range(count)})


if __name__ == "__main__":
    raise SystemExit(main())
