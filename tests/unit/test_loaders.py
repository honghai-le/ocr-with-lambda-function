import io
import zipfile

import pytest
from PIL import Image
from pypdf import PdfReader

from domain.errors import DocumentReadError, DocumentTooLargeError
from domain.models import ContentType, Segment, SourceFile, VisualInput, VisualKind
from infrastructure.loaders.image_loader import ImageLoader
from infrastructure.loaders.image_normalizer import ImageNormalizer
from infrastructure.loaders.pdf_loader import PdfLoader
from infrastructure.loaders.tabular_loaders import CsvLoader, XlsxLoader
from tests.factories import make_image, make_pdf, make_xlsx


def normalizer(**overrides) -> ImageNormalizer:
    options = {"max_long_edge": 2576, "max_bytes": 3_750_000, "max_frames": 50, **overrides}
    return ImageNormalizer(**options)


def open_image(data: bytes) -> Image.Image:
    return Image.open(io.BytesIO(data))


class TestImageNormalizer:
    def test_native_image_passes_through_untouched(self):
        data = make_image(image_format="JPEG")
        [image] = normalizer().normalize(data)
        assert image.media_type == "image/jpeg"
        assert image.data == data

    def test_unsupported_format_is_converted_to_png(self):
        [image] = normalizer().normalize(make_image(image_format="BMP"))
        assert image.media_type == "image/png"
        assert open_image(image.data).format == "PNG"

    def test_large_image_is_downscaled(self):
        [image] = normalizer(max_long_edge=100).normalize(make_image(size=(400, 200)))
        assert open_image(image.data).size == (100, 50)

    def test_oversized_bytes_fall_back_to_jpeg(self):
        noisy = Image.effect_noise((800, 800), 100).convert("RGB")
        buffer = io.BytesIO()
        noisy.save(buffer, format="PNG")
        [image] = normalizer(max_bytes=200_000).normalize(buffer.getvalue())
        assert image.media_type == "image/jpeg"
        assert len(image.data) <= 200_000

    def test_transparency_is_flattened_onto_white(self):
        data = make_image(image_format="PNG", mode="RGBA", color=(0, 0, 0, 0))
        [image] = normalizer(max_long_edge=50).normalize(data)
        assert open_image(image.data).convert("RGB").getpixel((0, 0)) == (255, 255, 255)

    def test_multipage_tiff_becomes_one_image_per_page(self):
        frames = [Image.new("L", (50, 50), shade) for shade in (0, 128, 255)]
        buffer = io.BytesIO()
        frames[0].save(buffer, format="TIFF", save_all=True, append_images=frames[1:])
        assert len(normalizer().normalize(buffer.getvalue())) == 3
        with pytest.raises(DocumentTooLargeError):
            normalizer(max_frames=2).normalize(buffer.getvalue())

    def test_garbage_raises_read_error(self):
        with pytest.raises(DocumentReadError):
            normalizer().normalize(b"\x89PNG not really")


def test_image_loader_labels_pages():
    frames = [Image.new("L", (40, 40)) for _ in range(2)]
    buffer = io.BytesIO()
    frames[0].save(buffer, format="TIFF", save_all=True, append_images=frames[1:])
    items = ImageLoader(normalizer()).load(SourceFile("scan.tiff", buffer.getvalue()))
    assert [i.label for i in items] == ["page 1 of 2", "page 2 of 2"]
    assert all(i.kind is VisualKind.IMAGE for i in items)


class TestPdfLoader:
    def loader(self, **overrides) -> PdfLoader:
        options = {"pages_per_chunk": 10, "max_chunk_bytes": 20_000_000, "max_pages": 200, **overrides}
        return PdfLoader(**options)

    def test_small_pdf_is_sent_untouched(self):
        data = make_pdf(3)
        [item] = self.loader().load(SourceFile("a.pdf", data))
        assert item.data == data
        assert (item.label, item.page_count) == ("pages 1-3", 3)

    def test_large_pdf_is_chunked_by_pages(self):
        items = self.loader(pages_per_chunk=4).load(SourceFile("a.pdf", make_pdf(10)))
        assert [i.label for i in items] == ["pages 1-4", "pages 5-8", "pages 9-10"]
        assert [len(PdfReader(io.BytesIO(i.data)).pages) for i in items] == [4, 4, 2]

    def test_chunks_over_byte_limit_are_halved(self):
        limit = len(make_pdf(2)) + 50
        items = self.loader(pages_per_chunk=8, max_chunk_bytes=limit).load(SourceFile("a.pdf", make_pdf(8)))
        assert all(len(i.data) <= limit for i in items)
        assert sum(i.page_count for i in items) == 8
        assert items[-1].first_page + items[-1].page_count - 1 == 8

    def test_split_keeps_absolute_page_numbers(self):
        chunk = VisualInput(VisualKind.PDF, "application/pdf", make_pdf(5), label="pages 11-15",
                            first_page=11, page_count=5)
        parts = self.loader().split(chunk)
        assert [(p.label, p.page_count) for p in parts] == [("pages 11-12", 2), ("pages 13-15", 3)]
        assert self.loader().split(parts[0])[0].label == "page 11"

    def test_page_limit(self):
        with pytest.raises(DocumentTooLargeError):
            self.loader(max_pages=2).load(SourceFile("a.pdf", make_pdf(3)))

    def test_corrupt_pdf(self):
        with pytest.raises(DocumentReadError):
            self.loader().load(SourceFile("a.pdf", b"%PDF-1.7 broken"))


class TestXlsxLoader:
    def test_each_sheet_becomes_a_table(self):
        data = make_xlsx({"Sales": [["Region", "Total"], ["EU", 10]], "Empty": [], "Costs": [["Item"], ["Rent"]]})
        items = XlsxLoader(normalizer(), max_images=10).load(SourceFile("b.xlsx", data))
        assert [i.title for i in items] == ["Sheet: Sales", "Sheet: Costs"]
        assert all(isinstance(i, Segment) and i.content_type is ContentType.TABLE for i in items)
        assert items[0].markdown == "| Region | Total |\n| --- | --- |\n| EU | 10 |"

    def test_embedded_images_go_to_the_vision_model(self):
        buffer = io.BytesIO(make_xlsx({"S": [["a"]]}))
        with zipfile.ZipFile(buffer, "a") as archive:
            archive.writestr("xl/media/image1.png", make_image())
            archive.writestr("xl/media/image2.emf", b"not renderable")
        items = XlsxLoader(normalizer(), max_images=10).load(SourceFile("b.xlsx", buffer.getvalue()))
        assert isinstance(items[0], Segment)
        assert [(i.title, type(i).__name__) for i in items[1:]] == [("Embedded image: image1.png", "VisualInput")]

    def test_empty_workbook_is_unprocessable(self):
        [item] = XlsxLoader(normalizer(), max_images=10).load(SourceFile("b.xlsx", make_xlsx({"S": []})))
        assert item.content_type is ContentType.UNPROCESSABLE


class TestCsvLoader:
    def test_semicolon_csv_with_bom(self):
        data = "﻿name;qty\npen;2\n".encode("utf-8")
        [item] = CsvLoader().load(SourceFile("c.csv", data))
        assert item.markdown == "| name | qty |\n| --- | --- |\n| pen | 2 |"

    def test_latin1_csv(self):
        [item] = CsvLoader().load(SourceFile("c.csv", "city\nMünchen\n".encode("latin-1")))
        assert "München" in item.markdown

    def test_empty_csv(self):
        [item] = CsvLoader().load(SourceFile("c.csv", b"\n\n"))
        assert item.content_type is ContentType.UNPROCESSABLE
