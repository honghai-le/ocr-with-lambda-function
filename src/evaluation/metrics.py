"""Metrics for routing and OCR output. Pure functions, no I/O, no third-party packages.

Text      CER and WER (edit distance / reference length) and an order-free word F1
Numbers   F1 over the numbers in the text: the errors that cost most in business documents
Tables    cell F1 (each cell with its column header) and strict row F1
Diagrams  node F1 and edge F1 over the graph written as Mermaid or "A → B" lines
Routing   under-routing (content lost) and over-routing (money spent) against labelled pages
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Hashable, Iterable, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher

from domain.routing import ContentKind, PlanUnit, Route

# Exact Levenshtein is O(n*m); above this many cells, align with difflib first.
_EXACT_LIMIT = 4_000_000


# ----------------------------------------------------------------------------- basics


@dataclass(frozen=True)
class F1:
    matched: int
    expected: int  # in the reference
    produced: int  # in the output

    @property
    def precision(self) -> float:
        return self.matched / self.produced if self.produced else (1.0 if not self.expected else 0.0)

    @property
    def recall(self) -> float:
        return self.matched / self.expected if self.expected else (1.0 if not self.produced else 0.0)

    @property
    def f1(self) -> float:
        p, r = self.precision, self.recall
        return 2 * p * r / (p + r) if p + r else 0.0

    def __add__(self, other: F1) -> F1:
        return F1(self.matched + other.matched, self.expected + other.expected, self.produced + other.produced)


def multiset_f1(expected: Iterable[Hashable], produced: Iterable[Hashable]) -> F1:
    a, b = Counter(expected), Counter(produced)
    return F1(sum((a & b).values()), sum(a.values()), sum(b.values()))


def levenshtein(a: Sequence, b: Sequence) -> int:
    if len(a) < len(b):
        a, b = b, a
    previous = list(range(len(b) + 1))
    for i, x in enumerate(a, start=1):
        current = [i]
        for j, y in enumerate(b, start=1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (x != y)))
        previous = current
    return previous[-1]


def edit_distance(a: Sequence, b: Sequence) -> int:
    """Levenshtein distance; long inputs are aligned with difflib first, then measured exactly
    inside each changed block (exact whenever the alignment finds the same anchors)."""
    if len(a) * len(b) <= _EXACT_LIMIT:
        return levenshtein(a, b)
    total = 0
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "replace":
            block_a, block_b = a[i1:i2], b[j1:j2]
            total += levenshtein(block_a, block_b) if len(block_a) * len(block_b) <= _EXACT_LIMIT else max(len(block_a), len(block_b))
        elif tag != "equal":
            total += (i2 - i1) + (j2 - j1)
    return total


# ----------------------------------------------------------------------------- text

_FENCE = re.compile(r"^```.*$", re.M)
_TABLE_RULE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$", re.M)
_MARKUP = re.compile(r"[#*_>`|]|<br\s*/?>|^\s*[-+]\s+|^\s*\d+\.\s+", re.M)
_WORD = re.compile(r"\w+(?:[.,:/'’-]\w+)*|[^\w\s]", re.U)


def normalize_text(markdown: str) -> str:
    """Markdown to plain text: no markup, no table rules, unified Unicode and spacing."""
    text = unicodedata.normalize("NFKC", markdown)
    text = _FENCE.sub(" ", text)
    text = _TABLE_RULE.sub(" ", text)
    text = _MARKUP.sub(" ", text)
    return " ".join(text.split())


_CODE_BLOCK = re.compile(r"```.*?```", re.S)
_DESCRIPTION = re.compile(r"^\*\*Description\*\*\s*\n.*?(?=^#{1,6} |\Z)", re.S | re.M)


def content_only(markdown: str) -> str:
    """The extracted content without what is scored elsewhere or not extracted at all:
    the model's own **Description** paragraphs and code blocks (Mermaid, Chart.js)."""
    return _CODE_BLOCK.sub("\n", _DESCRIPTION.sub("", markdown))


def words(markdown: str) -> list[str]:
    return [w for w in _WORD.findall(normalize_text(markdown)) if w.strip()]


@dataclass(frozen=True)
class TextScore:
    cer: float  # character error rate: edits / reference characters (0 is perfect; can exceed 1)
    wer: float  # word error rate
    words: F1  # bag of words: ignores reading order

    @property
    def accuracy(self) -> float:
        return max(0.0, 1.0 - self.cer)


def text_score(reference: str, output: str) -> TextScore:
    """CER and WER from one word-level alignment, so they do not depend on line wrapping.

    Inside each changed block, characters are compared exactly, so "1O0" against "100"
    costs one character, not one word.
    """
    ref, out = words(reference), words(output)
    char_errors = word_errors = 0
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, ref, out, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        a, b = ref[i1:i2], out[j1:j2]
        word_errors += edit_distance(a, b) if tag == "replace" else len(a) + len(b)
        char_errors += edit_distance(" ".join(a), " ".join(b))
    ref_chars = len(" ".join(ref))
    return TextScore(
        cer=char_errors / ref_chars if ref_chars else float(bool(out)),
        wer=word_errors / len(ref) if ref else float(bool(out)),
        words=multiset_f1((w.casefold() for w in ref), (w.casefold() for w in out)),
    )


# ----------------------------------------------------------------------------- numbers

# A number not inside a word ("Q1" and "A4" are labels), thousands separated by commas.
# Space-separated thousands ("12 345") count as two numbers, the same way on both sides.
_NUMBER = re.compile(r"(?<![\w.])(~)?([-+\u2212]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)(?!\w)(%?)")


def numbers(markdown: str) -> list[tuple[float, bool]]:
    """(value, approximate) for every number in the text. "~" marks a value read off a chart axis."""
    found = []
    for approx, digits, _ in _NUMBER.findall(unicodedata.normalize("NFKC", markdown)):
        cleaned = digits.replace(",", "").replace("\u2212", "-")
        try:
            found.append((float(cleaned), bool(approx)))
        except ValueError:
            continue
    return found


def number_score(reference: str, output: str, *, tolerance: float = 0.05) -> F1:
    """Exact matches first; then numbers the output marks "~" may match within `tolerance`."""
    expected = Counter(round(v, 6) for v, _ in numbers(reference))
    produced = numbers(output)
    exact = Counter(round(v, 6) for v, approx in produced if not approx)
    matched_counter = expected & exact
    matched = sum(matched_counter.values())
    remaining = expected - matched_counter
    for value, approx in produced:
        if not approx:
            continue
        candidates = [v for v in remaining.elements() if abs(v - value) <= tolerance * max(abs(v), 1e-9)]
        if candidates:
            best = min(candidates, key=lambda v: abs(v - value))
            remaining[best] -= 1
            matched += 1
    return F1(matched, sum(expected.values()), len(produced))


# ----------------------------------------------------------------------------- tables


def extract_tables(markdown: str) -> list[list[list[str]]]:
    """GitHub-flavoured Markdown tables as lists of rows of cell text (rule rows removed)."""
    tables: list[list[list[str]]] = []
    current: list[list[str]] = []
    for line in markdown.splitlines():
        stripped = line.strip()
        if stripped.startswith("|") or (current and "|" in stripped):
            if _TABLE_RULE.fullmatch(stripped):
                continue
            cells = re.split(r"(?<!\\)\|", stripped.strip("|"))
            current.append([_cell(c) for c in cells])
        elif current:
            tables.append(current)
            current = []
    if current:
        tables.append(current)
    return [t for t in tables if t]


def _cell(text: str) -> str:
    return " ".join(normalize_text(text.replace("\\|", "|")).casefold().split())


@dataclass(frozen=True)
class TableScore:
    tables_expected: int
    tables_produced: int
    cells: F1  # (column header, cell) pairs: one misread header costs that column
    rows: F1  # whole rows: strict


def table_score(reference: str, output: str) -> TableScore:
    ref_tables, out_tables = extract_tables(reference), extract_tables(output)
    return TableScore(
        tables_expected=len(ref_tables),
        tables_produced=len(out_tables),
        cells=multiset_f1(_keyed_cells(ref_tables), _keyed_cells(out_tables)),
        rows=multiset_f1(_rows(ref_tables), _rows(out_tables)),
    )


def _keyed_cells(tables: list[list[list[str]]]) -> Iterable[tuple[str, str]]:
    for table in tables:
        header, *body = table
        for row in body:
            for i, cell in enumerate(row):
                if cell:
                    yield (header[i] if i < len(header) else str(i), cell)


def _rows(tables: list[list[list[str]]]) -> Iterable[tuple[str, ...]]:
    for table in tables:
        for row in table[1:]:
            yield tuple(cell for cell in row)


# ----------------------------------------------------------------------------- diagrams

Edge = tuple[str, str, bool]  # source label, target label, directed

_MERMAID_BLOCK = re.compile(r"```mermaid\s*\n(.*?)```", re.S)
_MERMAID_NODE = re.compile(r"([A-Za-z_][\w-]*)\s*(\(\[|\[\(|\(\(|\[/|\[\\|\[|\(|\{\{|\{|>)\s*\"?(.*?)\"?\s*(\]\)|\)\]|\)\)|/\]|\\\]|\]|\)|\}\}|\})")


def _label(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).replace("<br>", " ").replace("#quot;", '"')
    text = re.sub(r"[\"'`*_]", "", text)
    return " ".join(text.casefold().split()).strip(" .:;,")


def extract_graph(markdown: str) -> tuple[set[str], set[Edge]]:
    """Nodes and edges from Mermaid flowcharts and from "A → B (label)" lines."""
    nodes: set[str] = set()
    edges: set[Edge] = set()
    for block in _MERMAID_BLOCK.findall(markdown):
        n, e = _mermaid_graph(block)
        nodes |= n
        edges |= e
    outside = _MERMAID_BLOCK.sub("", markdown)
    for line in outside.splitlines():
        if line.strip().startswith("|"):
            continue  # a table, not an edge list
        parts = re.split(r"\s*(<->|↔|⟷|<-|←|->|→|⟶|=>|⇒)\s*", line.strip().lstrip("-*+ ").strip())
        if len(parts) < 3:
            continue
        labels = [_label(re.sub(r"\s*\([^)]*\)\s*$", "", p)) for p in parts[0::2]]
        arrows = parts[1::2]
        for (a, b), arrow in zip(zip(labels, labels[1:]), arrows):
            if not a or not b:
                continue
            nodes |= {a, b}
            edges.add(_edge(a, b, arrow))
    return nodes, edges


def _edge(a: str, b: str, arrow: str) -> Edge:
    if arrow in ("<-", "←"):
        return (b, a, True)
    if arrow in ("<->", "↔", "⟷"):
        return (min(a, b), max(a, b), False)
    return (a, b, True)


def _mermaid_graph(block: str) -> tuple[set[str], set[Edge]]:
    labels: dict[str, str] = {}
    for node_id, _, text, _ in _MERMAID_NODE.findall(block):
        if text.strip():
            labels.setdefault(node_id, _label(text))
    edges: set[Edge] = set()
    for line in block.splitlines():
        line = line.strip()
        if not line or line.startswith(("flowchart", "graph", "%%", "classDef", "class ", "style", "subgraph", "end")):
            continue
        # Replace node definitions by their ids so the line becomes "a --> b --> c".
        bare = _MERMAID_NODE.sub(lambda m: m.group(1), line)
        tokens = re.split(r"\s*(<?[-=.]{2,}>?|<?-{2,}[^|>]*-{2,}>?)\s*(?:\|[^|]*\|)?\s*", bare)
        ids = [t.strip() for t in tokens[0::2]]
        arrows = tokens[1::2]
        for (a, b), arrow in zip(zip(ids, ids[1:]), arrows):
            if not a or not b:
                continue
            a_label, b_label = labels.get(a, _label(a)), labels.get(b, _label(b))
            if arrow.startswith("<") and arrow.endswith(">"):
                edges.add((min(a_label, b_label), max(a_label, b_label), False))
            elif arrow.startswith("<"):
                edges.add((b_label, a_label, True))
            elif arrow.endswith(">"):
                edges.add((a_label, b_label, True))
            else:
                edges.add((min(a_label, b_label), max(a_label, b_label), False))
    nodes = set(labels.values()) | {n for e in edges for n in e[:2]}
    return nodes, edges


@dataclass(frozen=True)
class GraphScore:
    nodes: F1
    edges: F1  # an edge counts only with the right two ends and the right direction


def graph_score(reference: str, output: str) -> GraphScore:
    ref_nodes, ref_edges = extract_graph(reference)
    out_nodes, out_edges = extract_graph(output)
    return GraphScore(multiset_f1(ref_nodes, out_nodes), multiset_f1(ref_edges, out_edges))


# ----------------------------------------------------------------------------- structure (no reference)


def structural_issues(markdown: str) -> list[str]:
    """Problems visible in an output without any reference: worth a human look."""
    issues = []
    if not markdown.strip():
        issues.append("empty output")
    if markdown.count("```") % 2:
        issues.append("unclosed code fence")
    for block in _MERMAID_BLOCK.findall(markdown):
        first = block.strip().splitlines()[0] if block.strip() else ""
        if not re.match(r"(flowchart|graph)\s+(TD|TB|BT|LR|RL)\b", first):
            issues.append(f"Mermaid block does not start with a flowchart header: {first[:40]!r}")
        elif not _mermaid_graph(block)[1]:
            issues.append("Mermaid flowchart without any edge")
    for number, table in enumerate(extract_tables(markdown), start=1):
        widths = Counter(len(row) for row in table)
        if len(widths) > 1:
            issues.append(f"table {number}: rows have different numbers of cells {sorted(widths)}")
    approximate = sum(1 for _, approx in numbers(markdown) if approx)
    if approximate:
        issues.append(f"{approximate} value(s) read off a chart axis (marked ~)")
    return issues


# ----------------------------------------------------------------------------- routing

_ROUTE_RANK = {Route.SKIP: 0, Route.LOCAL: 1, Route.LOCAL_WITH_FIGURES: 2, Route.VISION: 3}


def required_route(kind: ContentKind) -> Route:
    """The cheapest route that still reads a page of this kind completely. Born-digital
    tables and text columns are rebuilt locally from word positions."""
    if kind is ContentKind.BLANK:
        return Route.SKIP
    if kind in (ContentKind.TEXT, ContentKind.TABLE, ContentKind.COLUMNS):
        return Route.LOCAL
    if kind is ContentKind.TEXT_WITH_IMAGES:
        return Route.LOCAL_WITH_FIGURES
    return Route.VISION


@dataclass(frozen=True)
class RoutingCase:
    document: str
    expected: ContentKind
    predicted: PlanUnit

    @property
    def required(self) -> Route:
        return required_route(self.expected)

    @property
    def outcome(self) -> str:
        """"correct", "under" (content can be lost) or "over" (money spent for nothing).

        A table read locally as plain text is under-routed even though its route is
        right: its rows and columns are lost."""
        if (
            self.expected is ContentKind.TABLE
            and self.predicted.route in (Route.LOCAL, Route.LOCAL_WITH_FIGURES)
            and self.predicted.kind is not ContentKind.TABLE
        ):
            return "under"
        delta = _ROUTE_RANK[self.predicted.route] - _ROUTE_RANK[self.required]
        return "correct" if delta == 0 else ("under" if delta < 0 else "over")


@dataclass(frozen=True)
class RoutingScore:
    cases: tuple[RoutingCase, ...]

    def rate(self, outcome: str) -> float:
        return sum(1 for c in self.cases if c.outcome == outcome) / len(self.cases) if self.cases else 0.0

    @property
    def accuracy(self) -> float:
        return self.rate("correct")

    @property
    def under_routing(self) -> float:
        """Pages sent to a cheaper reader than they need: the error that loses content. Target: 0."""
        return self.rate("under")

    @property
    def over_routing(self) -> float:
        """Pages sent to Claude that the local reader would have read: the error that costs money."""
        return self.rate("over")

    @property
    def vision_share(self) -> float:
        """Share of pages that reach Claude (whole page or figures): the cost driver."""
        if not self.cases:
            return 0.0
        return sum(1 for c in self.cases if c.predicted.route in (Route.VISION, Route.LOCAL_WITH_FIGURES)) / len(self.cases)

    def confusion(self) -> dict[str, Counter]:
        """Expected kind -> counts of predicted kinds."""
        table: dict[str, Counter] = {}
        for case in self.cases:
            table.setdefault(case.expected.value, Counter())[case.predicted.kind.value] += 1
        return table

    def recall_by_kind(self) -> dict[str, float]:
        """Per expected kind: share of pages that got at least the route they need."""
        result = {}
        for kind in sorted({c.expected for c in self.cases}, key=lambda k: k.value):
            group = [c for c in self.cases if c.expected is kind]
            result[kind.value] = sum(1 for c in group if c.outcome != "under") / len(group)
        return result
