"""Evaluation metrics, the labelled-set manifest, and the routing and output reports."""

import json

import pytest

from domain.routing import ContentKind, PlanUnit, Route
from entrypoints.bootstrap import Container
from evaluation.cli import evaluate_routing, score_output
from evaluation.dataset import load_manifest
from evaluation.metrics import (
    F1,
    RoutingCase,
    RoutingScore,
    content_only,
    edit_distance,
    extract_graph,
    extract_tables,
    graph_score,
    levenshtein,
    number_score,
    numbers,
    required_route,
    structural_issues,
    table_score,
    text_score,
)
from infrastructure.config import Settings
from tests.factories import PdfPageSpec, make_rich_pdf, prose_lines


class TestText:
    def test_identical_text_scores_perfectly(self):
        score = text_score("# Title\n\nSome **bold** text.", "Title Some bold text.")
        assert (score.cer, score.wer, score.words.f1) == (0.0, 0.0, 1.0)

    def test_a_misread_character_costs_one_character(self):
        score = text_score("Total due 100 EUR", "Total due 1O0 EUR")
        assert score.cer == pytest.approx(1 / len("Total due 100 EUR"))
        assert score.wer == pytest.approx(1 / 4)

    def test_line_wrapping_does_not_count(self):
        assert text_score("one two\nthree four", "one two three\nfour").cer == 0.0

    def test_word_f1_ignores_order(self):
        score = text_score("alpha beta gamma", "gamma alpha beta")
        assert score.words.f1 == 1.0 and score.cer > 0

    def test_edit_distance(self):
        assert levenshtein("kitten", "sitting") == 3
        long_a, long_b = ["w"] * 3000, ["w"] * 2999 + ["x"]
        assert edit_distance(long_a, long_b) == 1  # aligned first, then exact

    def test_content_only_drops_descriptions_and_code(self):
        markdown = "## Chart\n\n| a |\n\n**Description**\n\nA bar chart.\n\n## Next\n\n```mermaid\nflowchart TD\n```\nEnd"
        assert "A bar chart" not in content_only(markdown)
        assert "flowchart" not in content_only(markdown)
        assert "## Next" in content_only(markdown) and "End" in content_only(markdown)


class TestNumbers:
    def test_extraction(self):
        assert numbers("Q1 rose 12% to 1,234.50; ~95 on the axis; ref 2025-117") == [
            (12.0, False),
            (1234.5, False),
            (95.0, True),
            (2025.0, False),
            (117.0, False),
        ]

    def test_exact_and_approximate_matches(self):
        assert number_score("120 and 80", "120 and 81") == F1(1, 2, 2)
        assert number_score("120 and 80", "~118 and ~95") == F1(1, 2, 2)


class TestTables:
    REFERENCE = "| Item | Qty |\n| --- | --- |\n| Paper | 12 |\n| Toner | 2 |"

    def test_extract(self):
        assert extract_tables("Intro\n\n" + self.REFERENCE + "\n\nAfter") == [
            [["item", "qty"], ["paper", "12"], ["toner", "2"]]
        ]

    def test_scores(self):
        perfect = table_score(self.REFERENCE, self.REFERENCE)
        assert (perfect.cells.f1, perfect.rows.f1) == (1.0, 1.0)
        one_wrong = table_score(self.REFERENCE, self.REFERENCE.replace("| 2 |", "| 3 |"))
        assert one_wrong.cells == F1(3, 4, 4)
        assert one_wrong.rows == F1(1, 2, 2)


class TestGraphs:
    MERMAID = '```mermaid\nflowchart LR\n    a(["Start"]) --> b{"OK?"}\n    b -->|"yes"| c["Ship"]\n    c <--> d[(DB)]\n```'

    def test_mermaid(self):
        nodes, edges = extract_graph(self.MERMAID)
        assert nodes == {"start", "ok?", "ship", "db"}
        assert edges == {("start", "ok?", True), ("ok?", "ship", True), ("db", "ship", False)}

    def test_arrow_lines_like_the_prompt_asks_for(self):
        nodes, edges = extract_graph("- Start → OK? (check)\n- Ship ← OK?\n| a -> b |")
        assert edges == {("start", "ok?", True), ("ok?", "ship", True)}

    def test_a_reversed_arrow_is_an_error(self):
        output = "Start → OK?\nShip → OK?\nShip ↔ DB"
        score = graph_score(self.MERMAID, output)
        assert score.nodes.f1 == 1.0
        assert score.edges == F1(2, 3, 3)


class TestStructure:
    def test_clean_output(self):
        assert structural_issues("| a | b |\n| --- | --- |\n| 1 | 2 |") == []

    def test_issues(self):
        issues = structural_issues("```mermaid\nsequenceDiagram\n```\n| a | b |\n| --- | --- |\n| 1 |\n~5\n```")
        assert any("unclosed" in i for i in issues)
        assert any("flowchart header" in i for i in issues)
        assert any("different numbers of cells" in i for i in issues)
        assert any("chart axis" in i for i in issues)
        assert structural_issues("  ") == ["empty output"]


class TestRoutingScore:
    def test_required_routes(self):
        assert required_route(ContentKind.BLANK) is Route.SKIP
        assert required_route(ContentKind.TEXT) is Route.LOCAL
        assert required_route(ContentKind.TEXT_WITH_IMAGES) is Route.LOCAL_WITH_FIGURES
        assert required_route(ContentKind.CHART) is Route.VISION
        # Born-digital tables and columns are rebuilt locally; layouts the code cannot split are not.
        assert required_route(ContentKind.TABLE) is Route.LOCAL
        assert required_route(ContentKind.COLUMNS) is Route.LOCAL
        assert required_route(ContentKind.TABLE_LAYOUT) is Route.VISION

    def test_a_table_read_as_plain_text_loses_its_structure(self):
        def outcome(kind, route):
            unit = PlanUnit("page 1", kind, route, "why", page=1)
            return RoutingCase("d.pdf", ContentKind.TABLE, unit).outcome

        assert outcome(ContentKind.TABLE, Route.LOCAL) == "correct"
        assert outcome(ContentKind.TEXT, Route.LOCAL) == "under"
        assert outcome(ContentKind.TEXT_WITH_IMAGES, Route.LOCAL_WITH_FIGURES) == "under"
        assert outcome(ContentKind.TABLE_LAYOUT, Route.VISION) == "over"

    def test_under_and_over_routing(self):
        def case(expected, kind, route):
            return RoutingCase("d.pdf", expected, PlanUnit("page 1", kind, route, "why", page=1))

        score = RoutingScore(
            (
                case(ContentKind.CHART, ContentKind.TEXT, Route.LOCAL),  # under: chart lost
                case(ContentKind.TEXT, ContentKind.GRAPHICS, Route.VISION),  # over: money
                case(ContentKind.SCANNED, ContentKind.SCANNED, Route.VISION),
                case(ContentKind.TEXT, ContentKind.TEXT, Route.LOCAL),
            )
        )
        assert (score.accuracy, score.under_routing, score.over_routing) == (0.5, 0.25, 0.25)
        assert score.vision_share == 0.5
        assert score.recall_by_kind() == {"chart": 0.0, "scanned": 1.0, "text": 1.0}
        assert score.confusion()["text"] == {"graphics": 1, "text": 1}


def write_set(tmp_path, pages: dict) -> object:
    files = tmp_path / "files"
    files.mkdir()
    (files / "doc.pdf").write_bytes(
        make_rich_pdf([PdfPageSpec(texts=prose_lines(10)), PdfPageSpec(images=[(0, 0, 612, 792)]), PdfPageSpec()])
    )
    (tmp_path / "gold.md").write_text("expected", encoding="utf-8")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps({"documents": [{"file": "files/doc.pdf", "pages": pages, "gold": "gold.md"}]}), encoding="utf-8"
    )
    return manifest


class TestManifest:
    def test_load(self, tmp_path):
        [document] = load_manifest(write_set(tmp_path, {"1": "text", "2-3": "scanned"}))
        assert document.file == tmp_path / "files" / "doc.pdf"
        assert document.gold == tmp_path / "gold.md"
        assert document.pages == {1: ContentKind.TEXT, 2: ContentKind.SCANNED, 3: ContentKind.SCANNED}

    def test_unknown_kind(self, tmp_path):
        with pytest.raises(ValueError, match="use one of"):
            load_manifest(write_set(tmp_path, {"1": "prose"}))


def test_routing_evaluation_needs_no_api_key(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    manifest = write_set(tmp_path, {"1": "text", "2": "scanned", "3": "chart"})
    report = evaluate_routing(Container(Settings.from_env({})), load_manifest(manifest))
    data = report.as_dict()
    assert data["pages"] == 3
    assert data["under_routing"] == pytest.approx(1 / 3)  # page 3 is blank but labelled a chart
    assert data["errors"][0]["outcome"] == "under" and data["errors"][0]["page"] == 3
    assert "under-routed" in report.as_text()


def test_score_output():
    expected = "| Q | Value |\n| --- | --- |\n| Q1 | 120 |\n\n```mermaid\nflowchart TD\n    a[\"A\"] --> b[\"B\"]\n```"
    output = "| Q | Value |\n| --- | --- |\n| Q1 | 120 |\n\nA → B\n\n**Description**\n\nA two-step process."
    score = score_output("doc", expected, output)
    assert score.numbers.f1 == 1.0 and score.tables.cells.f1 == 1.0
    assert score.graph.edges.f1 == 1.0
    assert score.as_dict()["diagram_edge_f1"] == 1.0
