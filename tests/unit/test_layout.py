"""Tables and text columns read from word positions (domain.layout): pure geometry."""

import pytest

from domain.layout import (
    Rule,
    Word,
    column_texts,
    group_lines,
    merge_rules,
    read_layout,
    split_line,
    stream_text,
)

SIZE = 11.0
ROWS = [("Item", "Qty", "Price"), ("Paper", "12", "4.50"), ("Toner cartridge", "2", "61.00"), ("Stapler", "1", "9.90")]


def words_at(x: float, y: float, text: str, order: int = 0) -> list[Word]:
    """Words as a PDF would place them: about half an em per character, a space between."""
    words, left = [], x
    for n, word in enumerate(text.split()):
        width = 0.5 * SIZE * len(word)
        words.append(Word(word, (left, y - 0.2 * SIZE, left + width, y + 0.9 * SIZE), order + n))
        left += width + 0.28 * SIZE
    return words


def table_words(xs=(80, 300, 420), top=660, step=18, rows=ROWS) -> list[Word]:
    words = words_at(72, 740, "Order summary") + words_at(72, 720, "The report describes the year.")
    for r, row in enumerate(rows):
        for x, cell in zip(xs, row):
            words += words_at(x, top - r * step, cell)
    return words + words_at(72, 560, "Text after the table.")


class TestLines:
    def test_words_on_one_baseline_form_a_line(self):
        lines = group_lines(words_at(300, 700, "right") + words_at(72, 701, "left side") + words_at(72, 680, "below"))
        assert [line.text for line in lines] == ["left side right", "below"]

    def test_a_line_is_cut_at_a_wide_gap(self):
        [line] = group_lines(words_at(72, 700, "Name") + words_at(200, 700, "John Smith"))
        assert [[w.text for w in piece] for piece in split_line(line, 1.5 * 12)] == [["Name"], ["John", "Smith"]]

    def test_a_line_is_cut_at_a_vertical_rule_even_where_the_gap_is_small(self):
        [line] = group_lines(words_at(72, 700, "12") + words_at(90, 700, "4.50"))
        assert len(split_line(line, 1.5 * 12)) == 1
        rule = Rule(False, 86, 690, 720)
        assert len(split_line(line, 1.5 * 12, [rule])) == 2

    def test_collinear_segments_are_joined(self):
        cells = [Rule(True, 600.2, 72, 200), Rule(True, 600, 200, 280), Rule(True, 599.8, 281, 360)]
        assert merge_rules(cells + [Rule(True, 600, 400, 450)]) == [
            Rule(True, 600, 72, 360),
            Rule(True, 600, 400, 450),
        ]


class TestTables:
    def test_unruled_table(self):
        layout = read_layout(table_words())
        [grid] = layout.grids
        assert grid.rows == tuple(ROWS)
        assert not grid.ruled and grid.columns == 3 and grid.fill_ratio == 1.0
        assert (grid.spanning, grid.merged, layout.tabular_lines) == (0, 0, 0)
        assert [line.text for line in layout.lines[: grid.first_line]] == ["Order summary", "The report describes the year."]
        assert layout.lines[grid.last_line + 1].text == "Text after the table."

    def test_ruled_table_drawn_cell_by_cell_with_a_wrapped_cell(self):
        rows = [("Item", "Qty", "Price"), ("Paper", "12", "4.50"), ("Long", "1", "9.90")]
        tops, xs = [680, 660, 640, 610], (72, 120, 150, 200)
        words = [w for r, row in enumerate(rows) for x, cell in zip(xs, row) for w in words_at(x + 4, tops[r] - 14, cell)]
        words += words_at(76, 640 - 28, "name")  # second line of "Long name"
        rules = [Rule(True, y, a, b) for y in tops for a, b in zip(xs, xs[1:])]
        rules += [Rule(False, x, tops[r + 1], tops[r]) for r in range(3) for x in xs]
        [grid] = read_layout(words, rules).grids
        assert grid.ruled and grid.column_edges == xs
        assert grid.rows == (("Item", "Qty", "Price"), ("Paper", "12", "4.50"), ("Long name", "1", "9.90"))
        assert grid.box == pytest.approx((72, 610, 200, 680), abs=0.5)

    def test_rules_around_the_body_only_do_not_merge_rows(self):
        rules = [Rule(True, y, 72, 500) for y in (676, 657, 604)] + [Rule(False, x, 604, 676) for x in (72, 290, 410, 500)]
        [grid] = read_layout(table_words(), rules).grids
        assert grid.ruled and grid.rows == tuple(ROWS)

    def test_booktabs_rules_belong_to_the_table(self):
        rules = [Rule(True, y, 72, 500) for y in (676, 657, 604)]
        [grid] = read_layout(table_words(), rules).grids
        assert not grid.ruled and grid.rows == tuple(ROWS)
        assert grid.box == pytest.approx((72, 604, 500, 676), abs=0.5)

    def test_a_note_across_the_columns_is_spanning(self):
        words = table_words(step=28) + words_at(80, 660 - 2 * 28 - 14, "Prices include the delivery to the warehouse")
        [grid] = read_layout(words).grids
        assert grid.spanning == 1

    def test_a_heading_across_the_first_line_is_allowed(self):
        words = words_at(80, 680, "Office supplies ordered in the spring") + table_words()
        [grid] = read_layout(words, [Rule(False, x, 600, 690) for x in (76, 290, 410, 500)]).grids
        assert grid.ruled and grid.spanning == 0 and grid.rows[0][0].startswith("Office")

    def test_two_pieces_in_one_column_are_merged(self):
        # The long label runs into the Qty column, so no white space separates the two:
        # "Paper" and "12" then fall into one column.
        rows = [*ROWS, ("Total for the whole order of office supplies", "", "75.40")]
        [grid] = read_layout(table_words(xs=(80, 300, 420), rows=rows)).grids
        assert grid.merged >= 1

    def test_lines_far_apart_are_not_a_grid(self):
        layout = read_layout(table_words(step=40))
        assert layout.grids == () and layout.tabular_lines == 4

    def test_two_split_lines_are_not_a_grid(self):
        layout = read_layout(table_words(rows=ROWS[:2]))
        assert layout.grids == () and layout.tabular_lines == 2


class TestColumns:
    LEFT = ["Sales grew in all four regions", "this year, led by the north.", "", "The team opened two offices"]
    RIGHT = ["Next year the board plans to", "invest in the warehouse and", "faster delivery for customers", "in the south of the country."]

    def page(self) -> list[Word]:
        words = words_at(72, 740, "Annual review")
        for i, (left, right) in enumerate(zip(self.LEFT, self.RIGHT)):
            words += words_at(72, 700 - i * 14, left) + words_at(320, 700 - i * 14, right)
        return words

    def test_read_column_by_column_with_paragraphs(self):
        [grid] = read_layout(self.page()).grids
        assert grid.columns == 2 and min(grid.column_words) >= 4
        assert column_texts(grid) == [
            "Sales grew in all four regions\nthis year, led by the north.\n\nThe team opened two offices",
            "\n".join(self.RIGHT),
        ]

    def test_a_blank_line_in_both_columns_ends_a_paragraph(self):
        words = words_at(72, 700, "First paragraph of the left side") + words_at(320, 700, "First paragraph of the right side")
        words += words_at(72, 686, "continues on this line here") + words_at(320, 686, "continues on this line too")
        for y in (658, 644):
            words += words_at(72, y, "A second paragraph on the left") + words_at(320, y, "A second paragraph on the right")
        [grid] = read_layout(words).grids
        assert column_texts(grid)[0] == (
            "First paragraph of the left side\ncontinues on this line here\n\n"
            "A second paragraph on the left\nA second paragraph on the left"
        )

    def test_text_outside_grids_keeps_the_content_order(self):
        # Two columns whose lines do not line up: each line holds one column's text.
        words = words_at(72, 700, "left one", order=0) + words_at(72, 686, "left two", order=10)
        words += words_at(320, 707, "right one", order=20) + words_at(320, 693, "right two", order=30)
        layout = read_layout(words)
        assert layout.grids == ()
        assert stream_text(layout.lines) == "left one\nleft two\nright one\nright two"
