"""Page routing: the pure rules (domain.routing), the PDF profiler and the routed loader."""

import io

import pytest
from PIL import Image

from domain.errors import DocumentReadError, DocumentTooLargeError
from domain.models import ContentType, Segment, SourceFile, VisualInput, VisualKind
from domain.routing import (
    ContentKind,
    PageProfile,
    PlacedImage,
    Route,
    RoutingThresholds,
    count_garbage,
    count_tabular_lines,
    coverage_ratio,
    decide_page,
    figure_boxes,
    merge_boxes,
)
from infrastructure.loaders.image_normalizer import ImageNormalizer
from infrastructure.loaders.pdf_loader import PdfLoader
from infrastructure.loaders.pdf_profiler import ProfiledPdf, render_scale
from infrastructure.loaders.routed_pdf_loader import RoutedPdfLoader
from tests.factories import PdfPageSpec, make_pdf, make_rich_pdf, prose_lines

PAGE = (0.0, 0.0, 612.0, 792.0)


def profile(**fields) -> PageProfile:
    return PageProfile(page_number=1, page_box=PAGE, **fields)


def image(left, bottom, right, top, px=(800, 600)) -> PlacedImage:
    return PlacedImage((left, bottom, right, top), *px)


# ----------------------------------------------------------------------------- rules


class TestDecidePage:
    def test_blank(self):
        unit = decide_page(profile())
        assert (unit.kind, unit.route) == (ContentKind.BLANK, Route.SKIP)

    def test_a_logo_alone_is_blank(self):
        assert decide_page(profile(images=(image(10, 10, 40, 40),))).route is Route.SKIP

    def test_born_digital_text_is_read_locally(self):
        unit = decide_page(profile(text_chars=1500, vector_paths=3))
        assert (unit.kind, unit.route) == (ContentKind.TEXT, Route.LOCAL)
        assert unit.page == 1 and unit.label == "page 1"

    def test_full_page_picture_is_a_scan(self):
        unit = decide_page(profile(images=(image(*PAGE),)))
        assert (unit.kind, unit.route) == (ContentKind.SCANNED, Route.VISION)

    def test_scan_with_an_invisible_ocr_layer_still_goes_to_claude(self):
        unit = decide_page(profile(images=(image(*PAGE),), invisible_text_chars=900))
        assert (unit.kind, unit.route) == (ContentKind.SCANNED, Route.VISION)
        assert "OCR layer" in unit.reason

    def test_large_pictures_with_real_text_are_an_image_layout(self):
        unit = decide_page(profile(images=(image(0, 0, 612, 600),), text_chars=400))
        assert (unit.kind, unit.route) == (ContentKind.IMAGE_LAYOUT, Route.VISION)

    def test_undecodable_text_layer_goes_to_claude(self):
        unit = decide_page(profile(text_chars=500, garbage_chars=200))
        assert (unit.kind, unit.route) == (ContentKind.UNREADABLE_TEXT, Route.VISION)

    def test_many_paths_mean_a_drawing(self):
        unit = decide_page(profile(text_chars=200, vector_paths=40))
        assert (unit.kind, unit.route) == (ContentKind.GRAPHICS, Route.VISION)

    def test_a_few_shapes_with_area_mean_a_small_chart(self):
        bars = tuple((100 + i * 100, 100, 160, 300) for i in range(4))
        unit = decide_page(profile(text_chars=200, vector_paths=6, shape_boxes=bars))
        assert (unit.kind, unit.route) == (ContentKind.GRAPHICS, Route.VISION)

    def test_a_chart_without_any_text_is_not_blank(self):
        bars = tuple((100 + i * 100, 100, 160, 300) for i in range(4))
        assert decide_page(profile(vector_paths=4, shape_boxes=bars)).route is Route.VISION

    def test_one_frame_around_text_is_not_a_drawing(self):
        unit = decide_page(profile(text_chars=800, vector_paths=1, shape_boxes=((50, 50, 560, 740),)))
        assert unit.route is Route.LOCAL

    def test_columns_of_text_go_to_claude(self):
        unit = decide_page(profile(text_chars=300, tabular_lines=6))
        assert (unit.kind, unit.route) == (ContentKind.TABLE_LAYOUT, Route.VISION)

    def test_text_with_a_photo_sends_only_the_photo(self):
        unit = decide_page(profile(text_chars=900, images=(image(100, 100, 300, 250),)))
        assert (unit.kind, unit.route) == (ContentKind.TEXT_WITH_IMAGES, Route.LOCAL_WITH_FIGURES)
        assert unit.figures == ((100, 100, 300, 250),)

    def test_rotated_page_with_a_photo_is_sent_whole(self):
        unit = decide_page(profile(text_chars=900, images=(image(100, 100, 300, 250),), rotation=90))
        assert unit.route is Route.VISION

    def test_thresholds_are_configurable(self):
        strict = RoutingThresholds(min_graphic_paths=5)
        assert decide_page(profile(text_chars=500, vector_paths=6), strict).route is Route.VISION
        assert decide_page(profile(text_chars=500, vector_paths=6)).route is Route.LOCAL


class TestGeometry:
    def test_coverage_counts_overlaps_once(self):
        half = (0, 0, 612, 396)
        assert coverage_ratio([half, half], PAGE) == pytest.approx(0.5, abs=0.02)
        assert coverage_ratio([], PAGE) == 0.0
        assert coverage_ratio([(-100, -100, 1000, 1000)], PAGE) == 1.0

    def test_touching_pictures_merge_into_one_figure(self):
        merged = merge_boxes([(0, 0, 100, 100), (101, 0, 200, 100), (400, 400, 450, 450)])
        assert merged == [(400, 400, 450, 450), (0, 0, 200, 100)]

    def test_small_pictures_are_not_figures(self):
        boxes = figure_boxes(profile(images=(image(10, 10, 40, 40), image(100, 100, 300, 300))))
        assert boxes == [(100, 100, 300, 300)]

    def test_tabular_lines(self):
        prose = [(72, 700 - i * 14, 540, 711 - i * 14) for i in range(5)]
        assert count_tabular_lines(prose) == 0
        table = [(x, 700 - r * 14, x + 30, 711 - r * 14) for r in range(4) for x in (72, 250, 400)]
        assert count_tabular_lines(table) == 4

    def test_garbage(self):
        assert count_garbage("Invoice total\n") == 0
        assert count_garbage("��ab\x07") == 4


# ----------------------------------------------------------------------------- PDF profiling

GRID_ROWS = [[(72, 700 - r * 14, "Item"), (250, 700 - r * 14, "12"), (400, 700 - r * 14, "9.50")] for r in range(4)]


def mixed_pdf() -> bytes:
    return make_rich_pdf(
        [
            PdfPageSpec(texts=prose_lines(20)),  # 1 text
            PdfPageSpec(images=[(0, 0, 612, 792)]),  # 2 scan
            PdfPageSpec(),  # 3 blank
            PdfPageSpec(texts=prose_lines(10), images=[(100, 100, 300, 250)]),  # 4 text + photo
            PdfPageSpec(texts=[(80, 700, "Start")], lines=[(x, 100, x, 500) for x in range(60, 600, 20)]),  # 5
            PdfPageSpec(texts=[cell for row in GRID_ROWS for cell in row]),  # 6 table
            PdfPageSpec(images=[(0, 0, 612, 792)], invisible_texts=[(72, 700, "Searchable scan")]),  # 7
        ]
    )


def routed(**pdf_options) -> RoutedPdfLoader:
    options = {"pages_per_chunk": 10, "max_chunk_bytes": 20_000_000, "max_pages": 50, **pdf_options}
    return RoutedPdfLoader(
        PdfLoader(**options), ImageNormalizer(max_long_edge=2576, max_bytes=3_750_000, max_frames=50)
    )


class TestProfiler:
    def test_measures_page_objects(self):
        with ProfiledPdf(mixed_pdf()) as pdf:
            assert len(pdf) == 7
            text, scan, blank, photo, drawing, table, ocr_layer = (pdf.profile(i) for i in range(7))
        assert text.text_chars > 1000 and not text.images and text.vector_paths == 0
        assert scan.image_coverage == 1.0 and scan.images[0].pixel_width == 64
        assert blank.text_chars == 0 and not blank.images
        assert photo.images[0].box == (100.0, 100.0, 400.0, 350.0)
        assert drawing.vector_paths == 27
        assert table.tabular_lines == 4
        assert ocr_layer.invisible_text_chars == len("Searchablescan") and ocr_layer.text_chars == 0

    def test_shapes_are_paths_with_an_area(self):
        pdf_bytes = make_rich_pdf(
            [PdfPageSpec(rects=[(100, 100, 50, 80)], lines=[(72, 60, 540, 60)])]
        )
        with ProfiledPdf(pdf_bytes) as pdf:
            page = pdf.profile(0)
        assert page.vector_paths == 2
        assert len(page.shape_boxes) == 1

    def test_text_and_figure_crop(self):
        with ProfiledPdf(mixed_pdf()) as pdf:
            assert pdf.text(0).startswith("The quarterly report")
            png = pdf.render_region(3, (100, 100, 400, 350), scale=2)
        assert Image.open(io.BytesIO(png)).size == (600, 500)

    def test_render_scale_follows_the_picture(self):
        assert render_scale(None, (0, 0, 100, 100)) == 2.0
        assert render_scale(PlacedImage((0, 0, 100, 100), 300, 300), (0, 0, 100, 100)) == 3.0
        assert render_scale(PlacedImage((0, 0, 100, 100), 4000, 4000), (0, 0, 100, 100)) == 4.0

    def test_unreadable_file(self):
        with pytest.raises(DocumentReadError):
            ProfiledPdf(b"%PDF-1.7 not really")


class TestRoutedPdfLoader:
    def test_plan(self):
        plan = routed().plan(SourceFile("m.pdf", mixed_pdf()))
        assert [(u.page, u.kind, u.route) for u in plan.units] == [
            (1, ContentKind.TEXT, Route.LOCAL),
            (2, ContentKind.SCANNED, Route.VISION),
            (3, ContentKind.BLANK, Route.SKIP),
            (4, ContentKind.TEXT_WITH_IMAGES, Route.LOCAL_WITH_FIGURES),
            (5, ContentKind.GRAPHICS, Route.VISION),
            (6, ContentKind.TABLE_LAYOUT, Route.VISION),
            (7, ContentKind.SCANNED, Route.VISION),
        ]
        assert plan.count(Route.VISION) == 4
        assert plan.vision_units == 5  # 4 pages + 1 figure

    def test_load_keeps_page_order_and_groups_vision_pages(self):
        items = routed().load(SourceFile("m.pdf", mixed_pdf()))
        summary = [
            (type(i).__name__, i.label, i.content_type if isinstance(i, Segment) else i.kind) for i in items
        ]
        assert summary == [
            ("Segment", "page 1", ContentType.TEXT),
            ("VisualInput", "page 2", VisualKind.PDF),
            ("Segment", "page 4", ContentType.TEXT),
            ("VisualInput", "page 4, figure 1", VisualKind.IMAGE),
            ("VisualInput", "pages 5-7", VisualKind.PDF),
        ]
        figure = items[3]
        assert figure.media_type == "image/png"
        assert items[4].first_page == 5 and items[4].page_count == 3

    def test_vision_runs_respect_the_chunk_size(self):
        items = routed(pages_per_chunk=2).load(SourceFile("m.pdf", mixed_pdf()))
        assert [i.label for i in items if isinstance(i, VisualInput) and i.kind is VisualKind.PDF] == [
            "page 2",
            "pages 5-6",
            "page 7",
        ]

    def test_all_vision_file_is_sent_as_before(self):
        scans = make_rich_pdf([PdfPageSpec(images=[(0, 0, 612, 792)])] * 3)
        [visual] = routed().load(SourceFile("s.pdf", scans))
        assert (visual.kind, visual.label, visual.data) == (VisualKind.PDF, "pages 1-3", scans)

    def test_blank_file(self):
        [item] = routed().load(SourceFile("b.pdf", make_pdf(2)))
        assert item.content_type is ContentType.UNPROCESSABLE
        assert "blank" in item.description

    def test_page_limit_still_applies(self):
        with pytest.raises(DocumentTooLargeError):
            routed(max_pages=2).load(SourceFile("m.pdf", mixed_pdf()))

    def test_split(self):
        loader = routed(pages_per_chunk=10)
        visual = next(i for i in loader.load(SourceFile("m.pdf", mixed_pdf())) if i.label == "pages 5-7")
        assert [p.label for p in loader.split(visual)] == ["page 5", "pages 6-7"]
        figure = VisualInput(VisualKind.IMAGE, "image/png", b"x", label="page 4, figure 1")
        assert loader.split(figure) == []
