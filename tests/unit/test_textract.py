from io import BytesIO

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError, NoCredentialsError
from PIL import Image
from pypdf import PdfReader

from domain.errors import VisionModelError
from domain.models import ContentType, VisualInput, VisualKind
from infrastructure.textract.blocks import blocks_to_markdown
from infrastructure.textract.vision_model import TextractVisionModel
from tests.factories import make_image, make_pdf


def word(block_id, text):
    return {"Id": block_id, "BlockType": "WORD", "Text": text}


def with_children(block, child_ids):
    return {**block, "Relationships": [{"Type": "CHILD", "Ids": child_ids}]}


def line(block_id, text, word_ids):
    return with_children({"Id": block_id, "BlockType": "LINE", "Text": text}, word_ids)


def cell(block_id, row, column, child_ids):
    return with_children({"Id": block_id, "BlockType": "CELL", "RowIndex": row, "ColumnIndex": column}, child_ids)


def table(block_id, cell_ids):
    return with_children({"Id": block_id, "BlockType": "TABLE"}, cell_ids)


INVOICE_BLOCKS = [
    {"Id": "p", "BlockType": "PAGE"},
    line("l1", "Invoice 42", ["w1", "w2"]),
    line("l2", "Item Qty", ["w3", "w4"]),
    line("l3", "Pen 2", ["w5", "w6"]),
    line("l4", "Total 2", ["w7", "w8"]),
    table("t1", ["c1", "c2", "c3", "c4"]),
    cell("c1", 1, 1, ["w3"]),
    cell("c2", 1, 2, ["w4"]),
    cell("c3", 2, 1, ["w5"]),
    cell("c4", 2, 2, ["w6"]),
    *(word(f"w{i}", text) for i, text in enumerate(["Invoice", "42", "Item", "Qty", "Pen", "2", "Total", "2"], 1)),
]


def text_page(text):
    return {"Blocks": [line("l1", text, ["w1"]), word("w1", text)]}


def client_error(code):
    return ClientError({"Error": {"Code": code, "Message": "details"}}, "AnalyzeDocument")


class FakeTextract:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def analyze_document(self, **params):
        self.calls.append(params)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class TestBlocksToMarkdown:
    def test_table_replaces_its_lines_in_reading_order(self):
        page = blocks_to_markdown(INVOICE_BLOCKS)
        assert page.markdown == "Invoice 42\n\n| Item | Qty |\n| --- | --- |\n| Pen | 2 |\n\nTotal 2"
        assert page.has_table and page.has_text

    def test_checkbox_cells_and_tables_without_lines(self):
        blocks = [
            table("t1", ["c1", "c2"]),
            cell("c1", 1, 1, ["w1"]),
            cell("c2", 1, 2, ["s1"]),
            word("w1", "Approved"),
            {"Id": "s1", "BlockType": "SELECTION_ELEMENT", "SelectionStatus": "SELECTED"},
        ]
        page = blocks_to_markdown(blocks)
        assert page.markdown == "| Approved | [x] |\n| --- | --- |"
        assert page.has_table and not page.has_text

    def test_empty_page(self):
        page = blocks_to_markdown([{"Id": "p", "BlockType": "PAGE"}])
        assert (page.markdown, page.has_table, page.has_text) == ("", False, False)


class TestTextractVisionModel:
    def test_pdf_chunk_is_sent_page_by_page(self):
        client = FakeTextract([text_page("one"), text_page("two"), text_page("three")])
        visual = VisualInput(VisualKind.PDF, "application/pdf", make_pdf(3), label="pages 4-6", first_page=4, page_count=3)

        segment = TextractVisionModel(client).extract(visual)

        assert segment.content_type is ContentType.TEXT
        assert segment.markdown == "one\n\ntwo\n\nthree"
        assert segment.model == "aws-textract"
        assert [len(PdfReader(BytesIO(call["Document"]["Bytes"])).pages) for call in client.calls] == [1, 1, 1]
        assert client.calls[0]["FeatureTypes"] == ["TABLES"]

    def test_mixed_content(self):
        visual = VisualInput(VisualKind.IMAGE, "image/png", make_image(), label="image")
        segment = TextractVisionModel(FakeTextract([{"Blocks": INVOICE_BLOCKS}])).extract(visual)
        assert segment.content_type is ContentType.MIXED

    def test_unreadable_page_is_noted_and_others_kept(self):
        client = FakeTextract([text_page("one"), client_error("BadDocumentException")])
        visual = VisualInput(VisualKind.PDF, "application/pdf", make_pdf(2), label="pages 1-2", page_count=2)
        segment = TextractVisionModel(client).extract(visual)
        assert segment.content_type is ContentType.TEXT
        assert segment.markdown == "one\n\n> AWS Textract could not read page 2 (BadDocumentException)."

    def test_nothing_readable_is_unprocessable(self):
        visual = VisualInput(VisualKind.IMAGE, "image/png", make_image(), label="image")
        segment = TextractVisionModel(FakeTextract([client_error("UnsupportedDocumentException")])).extract(visual)
        assert segment.content_type is ContentType.UNPROCESSABLE
        assert "UnsupportedDocumentException" in segment.description

        blank = TextractVisionModel(FakeTextract([{"Blocks": []}])).extract(visual)
        assert blank.content_type is ContentType.UNPROCESSABLE
        assert "found no text" in blank.description

    def test_png_and_jpeg_are_sent_unchanged(self):
        for image_format, media_type in (("PNG", "image/png"), ("JPEG", "image/jpeg")):
            data = make_image(image_format=image_format)
            client = FakeTextract([text_page("x")])
            TextractVisionModel(client).extract(VisualInput(VisualKind.IMAGE, media_type, data, label="image"))
            assert client.calls[0]["Document"]["Bytes"] == data

    @pytest.mark.parametrize(
        "data, media_type",
        [
            (make_image(image_format="GIF", mode="P"), "image/gif"),
            (make_image(image_format="WEBP"), "image/webp"),
            (make_image(mode="RGBA", color=(0, 0, 0, 0)), "image/png"),
        ],
    )
    def test_other_formats_and_transparency_become_opaque_png(self, data, media_type):
        client = FakeTextract([text_page("x")])
        TextractVisionModel(client).extract(VisualInput(VisualKind.IMAGE, media_type, data, label="image"))
        sent = Image.open(BytesIO(client.calls[0]["Document"]["Bytes"]))
        assert sent.format == "PNG" and sent.mode in ("RGB", "L")

    @pytest.mark.parametrize(
        "error, retryable",
        [
            (client_error("ThrottlingException"), True),
            (client_error("ProvisionedThroughputExceededException"), True),
            (client_error("AccessDeniedException"), False),
            (EndpointConnectionError(endpoint_url="https://textract.us-east-1.amazonaws.com"), True),
            (NoCredentialsError(), False),
        ],
    )
    def test_service_errors_raise(self, error, retryable):
        visual = VisualInput(VisualKind.IMAGE, "image/png", make_image(), label="image")
        with pytest.raises(VisionModelError) as caught:
            TextractVisionModel(FakeTextract([error])).extract(visual)
        assert caught.value.retryable is retryable
