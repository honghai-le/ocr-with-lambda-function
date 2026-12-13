"""Page routing: the pure rules (domain.routing), the PDF profiler and the routed loader."""

import io

import pytest
from PIL import Image

from domain.errors import DocumentReadError, DocumentTooLargeError
from domain.layout import Grid
from domain.models import ContentType, Segment, SourceFile, VisualInput, VisualKind
from domain.routing import (
    ContentKind,
    PageProfile,
    PlacedImage,
    Route,
    RoutingThresholds,
    classify_grid,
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

    def test_lines_in_columns_outside_any_table_go_to_claude(self):
        unit = decide_page(profile(text_chars=300, tabular_lines=6))
        assert (unit.kind, unit.route) == (ContentKind.TABLE_LAYOUT, Route.VISION)

    def test_a_born_digital_table_is_read_locally(self):
        unit = decide_page(profile(text_chars=400, grids=(grid(TABLE),)))
        assert (unit.kind, unit.route) == (ContentKind.TABLE, Route.LOCAL)
        assert unit.reason == "table of 4 rows x 3 columns read from word positions"

    def test_text_in_columns_is_read_locally(self):
        unit = decide_page(profile(text_chars=2000, grids=(grid([PROSE] * 12),)))
        assert (unit.kind, unit.route) == (ContentKind.COLUMNS, Route.LOCAL)

    def test_a_grid_the_code_cannot_split_sends_the_page_to_claude(self):
        unit = decide_page(profile(text_chars=400, grids=(grid(TABLE), grid(TABLE, spanning=1))))
        assert (unit.kind, unit.route) == (ContentKind.TABLE_LAYOUT, Route.VISION)

    def test_lines_in_columns_beside_a_table_send_the_page_to_claude(self):
        unit = decide_page(profile(text_chars=400, grids=(grid(TABLE),), tabular_lines=3))
        assert (unit.kind, unit.route) == (ContentKind.TABLE_LAYOUT, Route.VISION)

    def test_a_table_with_a_photo_sends_only_the_photo(self):
        unit = decide_page(profile(text_chars=400, grids=(grid(TABLE),), images=(image(100, 100, 300, 250),)))
        assert (unit.kind, unit.route) == (ContentKind.TABLE, Route.LOCAL_WITH_FIGURES)
        assert unit.reason == "table of 4 rows x 3 columns read from word positions, 1 figure(s) to Claude"

    def test_a_drawing_beside_a_table_still_goes_to_claude(self):
        unit = decide_page(profile(text_chars=400, grids=(grid(TABLE),), vector_paths=30))
        assert (unit.kind, unit.route) == (ContentKind.GRAPHICS, Route.VISION)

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


TABLE = [("Item", "Qty", "Price"), ("Paper", "12", "4.50"), ("Toner", "2", "61.00"), ("Stapler", "1", "9.90")]
PROSE = ("Revenue grew in every region", "The board approved the budget")


def grid(rows, *, edges=None, ruled=False, spanning=0, merged=0) -> Grid:
    edges = edges or tuple(72.0 + 150 * c for c in range(len(rows[0]) + 1))
    return Grid((72, 600, edges[-1], 700), tuple(rows), edges, 0, len(rows) - 1, ruled, spanning, merged)


class TestClassifyGrid:
    def test_short_cells_make_a_table(self):
        assert classify_grid(grid(TABLE)) is ContentKind.TABLE
        assert classify_grid(grid(TABLE, ruled=True)) is ContentKind.TABLE

    def test_even_columns_of_prose_are_text_columns(self):
        assert classify_grid(grid([PROSE] * 12)) is ContentKind.COLUMNS

    def test_a_ruled_grid_is_never_text_columns(self):
        assert classify_grid(grid([PROSE] * 12, ruled=True)) is None
        assert classify_grid(grid([("Risk", "The supplier may deliver late")] * 5, ruled=True)) is ContentKind.TABLE

    def test_long_cells_in_uneven_columns_are_unsure(self):
        rows = [("The supplier may deliver late", "Order from two suppliers at once")] * 5
        assert classify_grid(grid(rows, edges=(72.0, 150.0, 500.0))) is None

    def test_spanning_or_merged_pieces_are_unsure(self):
        assert classify_grid(grid(TABLE, spanning=1)) is None
        assert classify_grid(grid(TABLE, merged=1)) is None

    def test_a_sparse_grid_is_unsure(self):
        assert classify_grid(grid([("a", "", "", ""), ("", "b", "", ""), ("", "", "c", "")])) is None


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

GRID_ROWS = [[(72, 700 - r * 28, "Item"), (250, 700 - r * 28, "12"), (400, 700 - r * 28, "9.50")] for r in range(4)]
# A note across the columns in the middle of a table: the code cannot place it in a cell.
SPANNING_NOTE = (72, 630, "Prices include the delivery to the warehouse")


def mixed_pdf() -> bytes:
    return make_rich_pdf(
        [
            PdfPageSpec(texts=prose_lines(20)),  # 1 text
            PdfPageSpec(images=[(0, 0, 612, 792)]),  # 2 scan
            PdfPageSpec(),  # 3 blank
            PdfPageSpec(texts=prose_lines(10), images=[(100, 100, 300, 250)]),  # 4 text + photo
            PdfPageSpec(texts=[(80, 700, "Start")], lines=[(x, 100, x, 500) for x in range(60, 600, 20)]),  # 5
            PdfPageSpec(texts=[cell for row in GRID_ROWS for cell in row] + [SPANNING_NOTE]),  # 6 table + note
            PdfPageSpec(images=[(0, 0, 612, 792)], invisible_texts=[(72, 700, "Searchable scan")]),  # 7
        ]
    )


def routed(**pdf_options) -> RoutedPdfLoader:
    options = {"pages_per_chunk": 10, "max_chunk_bytes": 20_000_000, "max_pages": 50, **pdf_options}
    return RoutedPdfLoader(
        PdfLoader(**options), ImageNormalizer(max_long_edge=2576, max_bytes=3_750_000, max_frames=50)
    )


OFFICE = [("Item", "Qty", "Price"), ("Paper", "12", "4.50"), ("Toner", "2", "61.00"), ("Stapler", "1", "9.90")]


def table_page(**spec) -> PdfPageSpec:
    texts = [(72, 740, "Office supplies")]
    texts += [(76 + c * 120, 696 - r * 20, cell) for r, row in enumerate(OFFICE) for c, cell in enumerate(row)]
    return PdfPageSpec(texts=texts, **spec)


def cell_borders() -> list[tuple[float, float, float, float]]:
    """The table's borders drawn cell by cell, as word processors do: 31 short lines."""
    xs, ys = (72, 192, 312, 432), [710 - r * 20 for r in range(5)]
    lines = [(a, y, b, y) for y in ys for a, b in zip(xs, xs[1:])]
    return lines + [(x, ys[r + 1], x, ys[r]) for r in range(4) for x in xs]


def columns_page() -> PdfPageSpec:
    left = ["Sales grew in all four regions", "this year, led by the north.", "", "The team opened two offices"]
    right = ["Next year the board plans to", "invest in the warehouse and", "faster delivery for customers", "in the south of the country."]
    texts = [(72, 740, "Annual review")]
    texts += [(x, 700 - i * 14, line) for x, side in ((72, left), (320, right)) for i, line in enumerate(side) if line]
    return PdfPageSpec(texts=texts)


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
        assert table.tabular_lines == 0 and [grid.spanning for grid in table.grids] == [1]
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

    def test_reads_a_table_from_word_positions(self):
        with ProfiledPdf(make_rich_pdf([table_page()])) as pdf:
            page = pdf.profile(0)
            layout = pdf.layout(0)
        [table] = page.grids
        assert table.rows == tuple(OFFICE) and page.tabular_lines == 0
        assert layout is not None and layout.lines[0].text == "Office supplies"

    def test_the_lines_of_a_ruled_table_are_its_borders_not_a_drawing(self):
        with ProfiledPdf(make_rich_pdf([table_page(lines=cell_borders()), PdfPageSpec(lines=cell_borders())])) as pdf:
            table, drawing = pdf.profile(0), pdf.profile(1)
        assert table.grids[0].ruled and table.grids[0].rows == tuple(OFFICE)
        assert (table.table_paths, table.vector_paths) == (31, 0)
        assert decide_page(table).kind is ContentKind.TABLE
        assert decide_page(drawing).kind is ContentKind.GRAPHICS  # the same lines with no text

    def test_objects_inside_a_form_are_measured_on_the_page(self):
        spec = PdfPageSpec(images=[(0, 0, 200, 100)], lines=[(0, 0, 300, 0)], form=(0.5, 100, 300))
        with ProfiledPdf(make_rich_pdf([spec])) as pdf:
            page = pdf.profile(0)
        assert page.images[0].box == pytest.approx((100, 300, 200, 350))
        assert page.vector_paths == 1

    def test_a_rotated_page_is_not_read_for_tables(self):
        with ProfiledPdf(make_rich_pdf([table_page(rotation=90)])) as pdf:
            page = pdf.profile(0)
            assert pdf.layout(0) is None
        assert page.grids == () and page.tabular_lines == 4
        assert decide_page(page).kind is ContentKind.TABLE_LAYOUT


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

    def test_tables_and_columns_are_read_locally(self):
        pdf_bytes = make_rich_pdf([table_page(lines=cell_borders()), columns_page()])
        items = routed().load(SourceFile("t.pdf", pdf_bytes))
        assert [(i.label, i.content_type, i.markdown) for i in items] == [
            ("page 1", ContentType.TEXT, "Office supplies"),
            (
                "page 1, table 1",
                ContentType.TABLE,
                "| Item | Qty | Price |\n| --- | --- | --- |\n| Paper | 12 | 4.50 |\n"
                "| Toner | 2 | 61.00 |\n| Stapler | 1 | 9.90 |",
            ),
            ("page 2", ContentType.TEXT, "Annual review"),
            (
                "page 2",
                ContentType.TEXT,
                "Sales grew in all four regions\nthis year, led by the north.\n\nThe team opened two offices\n\n"
                "Next year the board plans to\ninvest in the warehouse and\nfaster delivery for customers\n"
                "in the south of the country.",
            ),
        ]

    def test_split(self):
        loader = routed(pages_per_chunk=10)
        visual = next(i for i in loader.load(SourceFile("m.pdf", mixed_pdf())) if i.label == "pages 5-7")
        assert [p.label for p in loader.split(visual)] == ["page 5", "pages 6-7"]
        figure = VisualInput(VisualKind.IMAGE, "image/png", b"x", label="page 4, figure 1")
        assert loader.split(figure) == []
