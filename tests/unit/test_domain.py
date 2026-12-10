from datetime import date, datetime

import pytest

from domain.composition import (
    UNPROCESSABLE_NOTICE,
    compose_markdown,
    markdown_table,
    overall_content_type,
)
from domain.errors import UnsupportedFileTypeError
from domain.file_type import detect_file_type
from domain.models import ContentType, FileType, Segment
from tests.factories import make_image, make_pdf


class TestDetectFileType:
    def test_magic_bytes_win_over_extension(self):
        assert detect_file_type("scan.txt", make_pdf(1)) is FileType.PDF
        assert detect_file_type("photo.pdf", make_image()) is FileType.IMAGE

    @pytest.mark.parametrize("image_format", ["PNG", "JPEG", "GIF", "BMP", "TIFF", "WEBP"])
    def test_images(self, image_format):
        assert detect_file_type("x", make_image(image_format=image_format)) is FileType.IMAGE

    def test_zip_needs_spreadsheet_extension(self):
        assert detect_file_type("Book.XLSX", b"PK\x03\x04rest") is FileType.SPREADSHEET
        with pytest.raises(UnsupportedFileTypeError):
            detect_file_type("report.docx", b"PK\x03\x04rest")

    def test_csv_by_extension(self):
        assert detect_file_type("data.csv", b"a,b\n1,2") is FileType.CSV

    def test_legacy_xls_is_rejected_with_hint(self):
        with pytest.raises(UnsupportedFileTypeError, match="xlsx"):
            detect_file_type("old.xls", b"\xd0\xcf\x11\xe0" + b"\x00" * 10)

    def test_unknown(self):
        with pytest.raises(UnsupportedFileTypeError):
            detect_file_type("notes.txt", b"hello")


class TestComposition:
    def test_overall_type(self):
        table = Segment(ContentType.TABLE, "|a|")
        text = Segment(ContentType.TEXT, "hi")
        bad = Segment(ContentType.UNPROCESSABLE, "")
        assert overall_content_type([table, bad]) is ContentType.TABLE
        assert overall_content_type([table, text]) is ContentType.MIXED
        assert overall_content_type([bad]) is ContentType.UNPROCESSABLE
        assert overall_content_type([]) is ContentType.UNPROCESSABLE

    def test_table_and_text_are_returned_as_is(self):
        segment = Segment(ContentType.TABLE, "| a |\n| --- |", description="ignored summary")
        assert compose_markdown([segment]) == "| a |\n| --- |\n"

    def test_diagram_gets_description(self):
        segment = Segment(ContentType.DIAGRAM, "- A → B", description="A flowchart.")
        assert compose_markdown([segment]) == "- A → B\n\n**Description**\n\nA flowchart.\n"

    def test_description_only_diagram(self):
        segment = Segment(ContentType.DIAGRAM, "", description="A photo of a bridge.")
        assert compose_markdown([segment]) == "**Description**\n\nA photo of a bridge.\n"

    def test_all_unprocessable_returns_single_notice_with_reasons(self):
        segments = [
            Segment(ContentType.UNPROCESSABLE, "", description="blank page"),
            Segment(ContentType.UNPROCESSABLE, "", description="blank page"),
        ]
        markdown = compose_markdown(segments)
        assert markdown.startswith(UNPROCESSABLE_NOTICE)
        assert markdown.count("blank page") == 1

    def test_partial_unprocessable_keeps_notice_in_place_and_titles(self):
        segments = [
            Segment(ContentType.TABLE, "| a |", title="Sheet: One"),
            Segment(ContentType.UNPROCESSABLE, "", description="too blurry", title="Embedded image: x.png"),
        ]
        markdown = compose_markdown(segments)
        assert markdown.index("## Sheet: One") < markdown.index("## Embedded image: x.png")
        assert "too blurry" in markdown


class TestMarkdownTable:
    def test_basic(self):
        assert markdown_table([["Name", "Qty"], ["Pen", 2]]) == "| Name | Qty |\n| --- | --- |\n| Pen | 2 |"

    def test_trims_empty_rows_and_columns(self):
        rows = [[None, None, None], [None, "A", "B", None], [None, 1, None], [None, None, None]]
        assert markdown_table(rows) == "| A | B |\n| --- | --- |\n| 1 |  |"

    def test_formats_values_and_escapes(self):
        rows = [["When", "Note", "Amount"], [datetime(2026, 1, 2), "a|b\nc", 3.0], [date(2026, 3, 4), None, 2.5]]
        table = markdown_table(rows)
        assert "| 2026-01-02 | a\\|b<br>c | 3 |" in table
        assert "| 2026-03-04 |  | 2.5 |" in table

    def test_blank_header_cells_get_names(self):
        assert markdown_table([["A", None], [1, 2]]).startswith("| A | Column 2 |")

    def test_empty(self):
        assert markdown_table([[None], []]) == ""
