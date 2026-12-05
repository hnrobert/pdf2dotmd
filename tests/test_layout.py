"""Text reconstruction: word gaps, blocks, headings, headers, tables."""

import re
from collections import Counter

from pdf_builder import ruled_box, text, text_lines

from pdf2dotmd.layout_analyzer import LayoutAnalyzer, join_chars
from pdf2dotmd.utils import is_scattered_letters

TWO_FONTS = {"/F1": "Helvetica", "/F2": "Helvetica-Bold"}


def _char(text, x0, size=10.0):
    """A pdfplumber-style character dict; the glyph is half an em wide."""
    return {"text": text, "x0": x0, "x1": x0 + size * 0.5, "size": size}


# --- words --------------------------------------------------------

def test_word_gap_is_a_space_even_without_a_space_glyph(convert):
    # TeX-style positioning: 0.02em kerning inside "Hello", 0.25-0.3em between
    # words.
    content = (
        "BT /F1 12 Tf 72 700 Td "
        "[(Hel)-20(lo)-300(world)-250(is)-250(ok)] TJ ET"
    )
    markdown, _ = convert({"content": content})
    assert "Hello world is ok" in markdown


def test_kerning_is_not_a_space(convert):
    content = "BT /F1 12 Tf 72 700 Td [(kern)-60(ed)] TJ ET"  # a 0.06em gap
    markdown, _ = convert({"content": content})
    assert "kerned" in markdown


def test_cjk_is_never_split_by_positioning_gaps():
    # Justified Chinese spreads its characters; that is not a word break.
    assert join_chars([_char("中", 0), _char("文", 6.5)]) == "中文"  # 0.15em
    assert join_chars([_char("a", 0), _char("b", 6.5)]) == "a b"


def test_scattered_letters_are_letter_fragments_not_words():
    scattered = is_scattered_letters
    assert scattered("ic aD am tr ic yn Xs")
    assert scattered("i aD") and scattered("t i")
    assert not scattered("Real Title")
    assert not scattered("1. Introduction")
    assert not scattered("AI") and not scattered("版本更新")


def test_ligatures_are_spelled_out():
    assert join_chars([_char("ﬁ", 0), _char("le", 5)]) == "file"
    offset = [_char("o", 0), _char("ﬀ", 5), _char("set", 10)]
    assert join_chars(offset) == "offset"


# --- blocks -------------------------------------------------------

def test_paragraphs_split_on_extra_leading(convert):
    # 1.2em inside paragraphs, 2.0em between them: too little whitespace
    # for the absolute-gap rule alone, as in tightly set documents.
    content = text(72, 700, "Heading Above", font="/F2", size=18)
    content += text_lines(72, 680, _lines("First", 4), 14.4)
    content += text_lines(72, 612.8, _lines("Second", 3), 14.4)
    content += text_lines(72, 560.0, _lines("Third", 3), 14.4)
    markdown, _ = convert({"content": content, "fonts": TWO_FONTS})
    assert "# Heading Above" in markdown
    assert re.search(r"line 4\.\n\nSecond paragraph line 1\.", markdown)
    assert re.search(r"line 3\.\n\nThird paragraph line 1\.", markdown)


def test_line_end_hyphenation_is_undone(convert):
    content = text_lines(72, 700, ["We then refac-", "toring the code."], 14.4)
    content += text_lines(
        72, 640, ["AE2DMS-CW-", "20511035-20512059)."], 14.4
    )
    markdown, _ = convert({"content": content})
    assert "We then refactoring the code." in markdown
    assert "AE2DMS-CW-20511035-20512059)." in markdown


def test_bold_needs_almost_every_character(convert):
    # "Label: value" is plain text with a bold word in it, not bold text.
    label = (
        "BT /F2 12 Tf 1 0 0 1 72 700 Tm (Label:) Tj "
        "/F1 12 Tf ( and a fairly long plain value) Tj ET\n"
    )
    content = label + text(72, 650, "Whole line bold", font="/F2")
    markdown, _ = convert({"content": content, "fonts": TWO_FONTS})
    assert "Label: and a fairly long plain value" in markdown
    assert "**Whole line bold**" in markdown


def test_scattered_letters_in_a_large_font_are_not_a_heading(convert):
    # What a diagonal watermark leaves on a line: letter fragments. Not a
    # heading, however large their font.
    watermark = text(72, 700, "ic aD am tr ic yn Xs", font="/F2", size=16)
    watermark += text(72, 672, "c mi na Dy c ra", font="/F2", size=16)
    title = text(72, 640, "Real Title", font="/F2", size=20)
    content = watermark + title + text_lines(72, 600, _lines("Body", 6), 14.4)
    markdown, _ = convert({"content": content, "fonts": TWO_FONTS})
    assert "# Real Title" in markdown
    assert "ic aD am tr ic yn Xs" in markdown
    assert not re.search(r"(?m)^#+ (ic aD|c mi)", markdown)


def test_heading_level_never_exceeds_six(convert):
    # Nine font sizes above the body, each more than 10% larger than the
    # last (closer sizes would merge into one block): Markdown has no ninth.
    content = text_lines(72, 700, _lines("Body", 6), 14.4)
    sizes = (36, 32, 28, 25, 22, 19.5, 17, 15, 13.5)
    for number, size in enumerate(sizes):
        content += text(72, 560 - number * 45,
                        f"Size {size}", font="/F2", size=size)
    markdown, _ = convert({"content": content, "fonts": TWO_FONTS})
    levels = re.findall(r"(?m)^(#+) ", markdown)
    assert len(levels) == len(sizes)
    assert max(len(level) for level in levels) == 6


def test_dense_small_text_does_not_turn_paragraphs_into_headings(convert):
    # Most of the characters are 6pt notes, the running text is 10pt. Taking
    # the most common size for the body would make every paragraph a heading.
    content = text(72, 700, "Report Title", font="/F2", size=14)
    paragraphs = _lines("Paragraph", 4)
    content += text_lines(72, 660, paragraphs, 12.0, size=10)
    content += text_lines(
        72, 560, [
            f"Note number {i} with plenty of tiny text" for i in range(8)],
        7.2, size=6,
    )
    markdown, _ = convert({"content": content, "fonts": TWO_FONTS})
    assert "# Report Title" in markdown
    assert paragraphs[0] in markdown
    assert not re.search(r"(?m)^#+ .*Paragraph paragraph", markdown)


def test_body_size_is_the_largest_size_that_matters():
    body = LayoutAnalyzer.body_size
    assert body(Counter({6.0: 600, 10.0: 400, 14.0: 20})) == 10.0
    assert body(Counter({9.0: 500, 76.4: 200})) == 9.0  # watermark letters
    assert body(Counter({12.0: 100})) == 12.0
    # nothing of a running-text size holds a large enough share
    assert body(Counter({28.0: 100})) is None
    assert body(Counter()) is None


# --- header / footer ----------------------------------------------


def test_text_wholly_in_the_header_band_is_a_running_header(convert):
    content = text(400, 760, "Running header") + text(72, 700, "Body text.")
    markdown, _ = convert({"content": content})
    assert "Running header" not in markdown
    assert "Body text." in markdown


def test_title_starting_in_the_header_band_is_kept(convert):
    # Top edge inside the band, the rest below it: a title, not a running
    # header.
    content = text(72, 725, "Title Touching The Band", font="/F2", size=20)
    markdown, _ = convert({"content": content, "fonts": TWO_FONTS})
    assert "Title Touching The Band" in markdown


def test_page_number_footer_is_dropped(convert):
    content = text(72, 700, "Body text.") + text(304, 40, "7")
    markdown, _ = convert({"content": content})
    assert "Body text." in markdown
    assert not re.search(r"^7$", markdown, re.MULTILINE)


# --- tables -------------------------------------------------------

def _ruled_page():
    content = text(400, 760, "Running header")
    content += text(72, 700, "Report Title", font="/F2", size=20)
    content += ruled_box(100, 400, 400, 500, columns=2, rows=2)
    content += text(110, 465, "Key") + text(260, 465, "Value")
    content += text(110, 415, "alpha") + text(260, 415, "beta")
    content += text(72, 300, "Paragraph below the table.")
    return {"content": content, "fonts": TWO_FONTS}


def test_elements_come_out_in_reading_order(convert):
    markdown, _ = convert(_ruled_page())
    title = markdown.index("Report Title")
    table = markdown.index("| Key | Value |")
    paragraph = markdown.index("Paragraph below the table.")
    assert title < table < paragraph


def test_table_text_is_not_repeated_as_prose(convert):
    markdown, _ = convert(_ruled_page())
    assert markdown.count("Key") == 1
    assert "Key Value" not in markdown


def test_text_crossing_a_frame_is_never_lost(convert):
    # The frame counts as a table and splits the sentence at its dividers, but
    # every character is in the output exactly once: the table holds what the
    # prose leaves out, and nothing is dropped from both sides at once.
    sentence = "Some text running right across every divider line"
    content = ruled_box(100, 300, 400, 340, columns=4) + \
        text(105, 315, sentence)
    markdown, _ = convert({"content": content})
    letters = re.sub(r"[|\s]|---", "", markdown)
    assert letters == sentence.replace(" ", "")


def test_table_with_empty_cells_is_still_a_table(convert):
    content = ruled_box(100, 400, 400, 500, columns=2, rows=2)
    content += text(110, 465, "Key") + text(260, 465, "Value")
    content += text(110, 415, "only cell filled")
    markdown, _ = convert({"content": content})
    assert "| Key | Value |" in markdown
    assert "| only cell filled | |" in markdown


def test_text_above_a_table_at_the_page_bottom_survives(convert):
    # Regression: this block used to be dropped as "overlapping" the table —
    # block and table boxes were compared across two y conventions.
    content = text(72, 720, "Top of page text")
    content += ruled_box(100, 100, 400, 200, columns=2)
    content += text(110, 140, "aa") + text(260, 140, "bb")
    markdown, _ = convert({"content": content})
    assert markdown.index("Top of page text") < markdown.index("| aa | bb |")


def test_single_column_box_stays_prose(convert):
    # A ruled one-column box (title frame over body frame, like a LaTeX
    # callout) is not a table.
    content = ruled_box(100, 300, 450, 360, columns=1, rows=2)
    content += text(110, 335, "Note: a callout")
    content += text(110, 310, "A note inside a one column box.")
    markdown, _ = convert({"content": content})
    assert "A note inside a one column box." in markdown
    assert "|" not in markdown


def _lines(prefix, count):
    return [f"{prefix} paragraph line {i}." for i in range(1, count + 1)]
