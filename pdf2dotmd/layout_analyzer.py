"""Layout analysis for reconstructing reading order from PDF spatial data."""

from __future__ import annotations

import logging
import re
import unicodedata
from collections import Counter
from functools import lru_cache
from typing import Optional

from .text_block import TextBlock

logger = logging.getLogger(__name__)

# Minimum gap (as fraction of page width) to detect a column boundary
COLUMN_GAP_MIN_FRACTION = 0.15

# Y-tolerance for grouping characters into lines (points)
DEFAULT_Y_TOLERANCE = 3.0

# Maximum vertical gap (as multiple of line height) to group lines into a block
BLOCK_MAX_GAP_LINES = 1.5

# Minimum horizontal overlap ratio for lines to be in the same block
BLOCK_MIN_OVERLAP = 0.5

# A line whose centre sits lower than this multiple of the document's usual
# line pitch below the previous line starts a new paragraph, even when the
# absolute gap is too small for BLOCK_MAX_GAP_LINES to fire (tight typesetting)
PARAGRAPH_PITCH_FACTOR = 1.5

# Consecutive-line pairs it takes before the document's line pitch is trusted
NORMAL_PITCH_MIN_SAMPLES = 6

# Lines set in sizes differing by more than this ratio never share a block: a
# heading, caption or running header set against body text is its own block
FONT_SIZE_CHANGE_RATIO = 1.1

# Share of a block's characters that must be set in a bold face for the block
# to count as bold: a bold label followed by plain text ("Name: value") is
# not bold text, whichever of the two happens to be longer
BOLD_CHAR_SHARE = 0.9

# Horizontal gap between two adjacent characters, as a fraction of the font
# size, above which they belong to different words. Typesetters that position
# every word themselves (TeX and friends) emit no space glyph at all, so the
# gap is the only word boundary in the character stream: kerning stays below
# ~0.08em while no word space is narrower than ~0.12em.
WORD_GAP_RATIO = 0.12

# Font size assumed for a character that reports none
DEFAULT_FONT_SIZE = 10.0

# Share of the page height, measured from the top and bottom edge, that holds
# running headers and footers rather than content
HEADER_ZONE = 0.08
FOOTER_ZONE = 0.08

# The running text is set in the largest font size that holds at least this
# share of all characters and is no larger than BODY_MAX_PT (see
# :meth:`LayoutAnalyzer.body_size`)
BODY_SHARE = 0.15
BODY_MAX_PT = 24.0


class _TextLine:
    """Internal intermediate: a single line of characters on a page."""

    __slots__ = (
        "chars",
        "text",
        "x0",
        "y0",
        "x1",
        "y1",
        "font_name",
        "font_size",
        "glyph_count",
        "bold_count",
    )

    def __init__(self):
        self.chars: list[dict] = []
        self.text: str = ""
        self.x0: float = float("inf")
        self.y0: float = float("inf")
        self.x1: float = 0.0
        self.y1: float = 0.0
        self.font_name: str = ""
        self.font_size: float = 0.0
        self.glyph_count: int = 0
        self.bold_count: int = 0

    def add_char(self, char: dict):
        self.chars.append(char)
        self.x0 = min(self.x0, char["x0"])
        self.y0 = min(self.y0, char["y0"])
        self.x1 = max(self.x1, char["x1"])
        self.y1 = max(self.y1, char["y1"])

    def finalize(self):
        if not self.chars:
            return
        self.chars.sort(key=lambda c: c["x0"])
        self.text = join_chars(self.chars)
        # Dominant font
        font_counter = Counter(c.get("fontname", "") for c in self.chars)
        self.font_name = font_counter.most_common(1)[0][0]
        size_counter = Counter(c.get("size", 0) for c in self.chars)
        self.font_size = size_counter.most_common(1)[0][0]
        glyphs = [c for c in self.chars if c["text"].strip()]
        self.glyph_count = len(glyphs)
        self.bold_count = sum(
            1 for c in glyphs if "bold" in c.get("fontname", "").lower()
        )

    @property
    def center_y(self) -> float:
        return (self.y0 + self.y1) / 2

    @property
    def width(self) -> float:
        return self.x1 - self.x0

    @property
    def height(self) -> float:
        return self.y1 - self.y0


@lru_cache(maxsize=None)
def _is_cjk(char: str) -> bool:
    """Whether ``char`` is a full-width (East Asian) glyph."""
    return len(char) == 1 and unicodedata.east_asian_width(char) in ("W", "F")


def _is_word_boundary(prev: dict, char: dict) -> bool:
    """Whether a horizontal gap separates two characters of a line."""
    # CJK text is set with inter-character spacing and has no word gaps.
    if _is_cjk(prev["text"]) and _is_cjk(char["text"]):
        return False
    # The smaller size keeps a space next to a large glyph (drop cap, inline
    # heading) from being measured against the large glyph's em.
    size = min(prev.get("size") or 0.0, char.get("size") or 0.0)
    if size <= 0:
        size = DEFAULT_FONT_SIZE
    return char["x0"] - prev["x1"] > WORD_GAP_RATIO * size


def join_chars(chars: list[dict]) -> str:
    """Concatenate a line's characters, inferring word breaks from gaps."""
    parts: list[str] = []
    prev: Optional[dict] = None
    for char in chars:
        if prev is not None and _is_word_boundary(prev, char):
            parts.append(" ")
        parts.append(char["text"])
        prev = char
    # A generator that emits both a space glyph and a positional gap would
    # otherwise yield doubled spaces.
    return re.sub(r" {2,}", " ", "".join(parts)).translate(LIGATURES)


# Ligature glyphs spelled out as their letters, so that "ﬁle" is found by a
# search for "file". Only these: NFKC would also rewrite full-width
# punctuation.
LIGATURES = str.maketrans({
    "ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl",
    "ﬃ": "ffi", "ﬄ": "ffl", "ﬅ": "st", "ﬆ": "st",
})

# A word broken with a hyphen at the end of a line
_LINE_END_HYPHEN = re.compile(r"[^\W_]-$", re.UNICODE)


def _append_line(parts: list[str], line: str) -> None:
    """Append ``line`` to a block's parts, undoing a line-end hyphenation."""
    if not parts:
        parts.append(line)
    elif _LINE_END_HYPHEN.search(parts[-1]) and line[0].isalnum():
        # A lowercase continuation is a syllable hyphen and is dropped; an
        # uppercase or digit one keeps it ("Self-Driving", "AE2DMS-CW-2051…").
        if line[0].islower():
            parts[-1] = parts[-1][:-1]
        parts.append(line)
    else:
        parts.append(" ")
        parts.append(line)


def _in_any_box(
    char: dict, bboxes: list[tuple[float, float, float, float]]
) -> bool:
    """Whether a character's centre lies in one of the boxes.

    Half-open like pdfplumber's cell membership, so a centre that falls exactly
    on a shared border is never counted twice.
    """
    cx = (char["x0"] + char["x1"]) / 2
    cy = (char["y0"] + char["y1"]) / 2
    return any(x0 <= cx < x1 and y0 <= cy < y1 for x0, y0, x1, y1 in bboxes)


def _line_pitch(prev: _TextLine, curr: _TextLine) -> Optional[float]:
    """Centre-to-centre distance between two lines, in em.

    None unless both lines report comparable font sizes — only such a pair
    can be running text, whose pitch says anything about paragraph breaks.
    """
    lower, upper = sorted((prev.font_size, curr.font_size))
    if lower <= 0 or upper > lower * FONT_SIZE_CHANGE_RATIO:
        return None
    return (prev.center_y - curr.center_y) / ((lower + upper) / 2)


class LayoutAnalyzer:
    """Analyze PDF page layout to reconstruct reading order.

    One instance per document: line-pitch statistics gathered while analysing a
    page carry over to the next ones, so that "normal" leading is a property of
    the document rather than of whichever page happens to hold more lists.
    """

    def __init__(self):
        self._header_texts: list[str] = []
        self._footer_texts: list[str] = []
        # Line pitches (em, 0.1 buckets) seen so far, for paragraph detection
        self._pitch_buckets: Counter = Counter()

    def analyze(
        self, page, page_number: int, exclude_bboxes: Optional[list] = None
    ) -> list[TextBlock]:
        """Analyze a pdfplumber page and return TextBlocks in reading order.

        ``exclude_bboxes`` lists ``(x0, y0, x1, y1)`` regions — in the same PDF
        user space as the returned blocks — whose text is emitted another way
        (as extracted table cells), so it must not also come out as prose. A
        character counts as excluded when its centre lies in one of the boxes
        — pdfplumber's own test for the cell a character belongs to — so
        exactly the characters the table holds are the ones left out here.
        """
        chars = page.chars
        if exclude_bboxes:
            chars = [c for c in chars if not _in_any_box(c, exclude_bboxes)]
        if not chars:
            logger.debug("Page %d has no text characters", page_number)
            return []

        page_width = page.width
        page_height = page.height

        # Step 1: Group characters into text lines
        lines = self._group_chars_to_lines(chars)

        # Step 2: Group lines into text blocks (paragraphs)
        blocks = self._group_lines_to_blocks(lines, page_number)

        # Step 3: Detect columns
        columns = self._detect_columns(blocks, page_width)

        # Step 4: Sort blocks into reading order
        ordered = self._apply_reading_order(blocks, columns, page_width)

        # Step 5: Detect headers/footers
        self._detect_headers_footers(ordered, page_height)

        # Step 6: Merge hyphenated line breaks
        self._merge_hyphenation(ordered)

        return ordered

    def analyze_multi_page(self, pages_with_numbers: list[tuple]) -> list[TextBlock]:
        """Analyze multiple pages and detect repeated headers/footers.

        pages_with_numbers: list of (page, page_number) tuples
        """
        all_blocks: list[TextBlock] = []
        per_page_top: list[tuple[str, int]] = []
        per_page_bottom: list[tuple[str, int]] = []

        for page, page_number in pages_with_numbers:
            blocks = self.analyze(page, page_number)
            if blocks:
                # topmost block (highest y1 in PDF coords = visually top)
                top_block = max(blocks, key=lambda b: b.y1)
                per_page_top.append((top_block.text.strip(), page_number))
                # bottommost block
                bottom_block = min(blocks, key=lambda b: b.y0)
                per_page_bottom.append((bottom_block.text.strip(), page_number))
            all_blocks.extend(blocks)

        # Mark repeated headers/footers across pages
        self._mark_repeated_elements(all_blocks, per_page_top, per_page_bottom)

        return all_blocks

    def _group_chars_to_lines(self, chars: list[dict]) -> list[_TextLine]:
        """Group characters into text lines by y-coordinate clustering."""
        if not chars:
            return []

        # Some PDF generators emit every glyph twice at the exact same
        # coordinates (a faux-bold / export artifact). Drop exact duplicate
        # glyphs first, otherwise each character is doubled in the output.
        # Two glyphs with identical text and identical position are never
        # legitimate adjacent characters (those are separated by their
        # advance width), so this is safe.
        seen: set = set()
        deduped: list[dict] = []
        for c in chars:
            key = (c["text"], round(c["x0"], 2), round(c["y0"], 2))
            if key in seen:
                continue
            seen.add(key)
            deduped.append(c)
        chars = deduped

        # Sort by y center descending (top of page first), then x. Use the same
        # bottom-origin y0/y1 system that _TextLine stores, so the center-y
        # comparison below is consistent (top/bottom are top-origin and must
        # not be mixed in here).
        sorted_chars = sorted(chars, key=lambda c: (-(c["y0"] + c["y1"]) / 2, c["x0"]))

        lines: list[_TextLine] = []
        current_line = _TextLine()

        for char in sorted_chars:
            char_cy = (char["y0"] + char["y1"]) / 2
            # Use adaptive tolerance based on font size
            tolerance = max(DEFAULT_Y_TOLERANCE, char.get("size", 12) * 0.4)

            if current_line.chars:
                line_cy = current_line.center_y
                if abs(char_cy - line_cy) <= tolerance:
                    current_line.add_char(char)
                else:
                    current_line.finalize()
                    if current_line.text.strip():
                        lines.append(current_line)
                    current_line = _TextLine()
                    current_line.add_char(char)
            else:
                current_line.add_char(char)

        if current_line.chars:
            current_line.finalize()
            if current_line.text.strip():
                lines.append(current_line)

        # Sort lines top-to-bottom
        lines.sort(key=lambda l: -l.center_y)
        return lines

    def _group_lines_to_blocks(self, lines: list[_TextLine], page_number: int) -> list[TextBlock]:
        """Group adjacent text lines into TextBlock paragraphs."""
        if not lines:
            return []

        normal_pitch = self._normal_line_pitch(lines)
        blocks: list[TextBlock] = []
        current_lines: list[_TextLine] = [lines[0]]

        for curr in lines[1:]:
            if self._starts_block(current_lines[-1], curr, normal_pitch):
                blocks.append(self._lines_to_block(current_lines, page_number))
                current_lines = [curr]
            else:
                current_lines.append(curr)

        if current_lines:
            blocks.append(self._lines_to_block(current_lines, page_number))

        return blocks

    def _normal_line_pitch(self, lines: list[_TextLine]) -> Optional[float]:
        """The document's usual distance between lines of running text, in em.

        Counted over every pair of neighbouring lines seen so far that overlap
        horizontally and share a font size, and taken as the *smallest* pitch
        that occurs often: lines inside a paragraph are set tighter than
        anything around them, so whatever the page is mostly made of — lists,
        steps — the paragraph pitch stays the reference. None until enough
        pairs agree, in which case only the absolute-gap rule applies.
        """
        for prev, curr in zip(lines, lines[1:]):
            pitch = _line_pitch(prev, curr)
            if pitch is None or not 0.3 < pitch < 3:
                continue
            if self._horizontal_overlap(prev, curr) < BLOCK_MIN_OVERLAP:
                continue
            self._pitch_buckets[round(pitch, 1)] += 1
        frequent = [
            pitch for pitch, count in self._pitch_buckets.items()
            if count >= NORMAL_PITCH_MIN_SAMPLES
        ]
        return min(frequent) if frequent else None

    def _starts_block(
        self, prev: _TextLine, curr: _TextLine, normal_pitch: Optional[float]
    ) -> bool:
        """Whether ``curr`` starts a new block instead of continuing prev."""
        if self._horizontal_overlap(prev, curr) < BLOCK_MIN_OVERLAP:
            return True

        # Check vertical gap
        avg_height = (prev.height + curr.height) / 2
        if avg_height <= 0:
            avg_height = 12
        # Positive means curr is below prev (y grows upwards)
        if prev.y0 - curr.y1 >= BLOCK_MAX_GAP_LINES * avg_height:
            return True

        # A line set in another size is another kind of text (heading, caption)
        lower, upper = sorted((prev.font_size, curr.font_size))
        if lower > 0 and upper > lower * FONT_SIZE_CHANGE_RATIO:
            return True

        # Extra leading between the lines marks a paragraph break even where
        # the whitespace is too little for the absolute rule above
        pitch = _line_pitch(prev, curr)
        if pitch is not None and normal_pitch is not None:
            return pitch > normal_pitch * PARAGRAPH_PITCH_FACTOR
        return False

    @staticmethod
    def _horizontal_overlap(a: _TextLine, b: _TextLine) -> float:
        """Calculate horizontal overlap ratio between two lines."""
        overlap = max(0.0, min(a.x1, b.x1) - max(a.x0, b.x0))
        min_width = min(a.width, b.width)
        if min_width <= 0:
            return 0.0
        return overlap / min_width

    def _lines_to_block(self, lines: list[_TextLine], page_number: int) -> TextBlock:
        """Merge multiple lines into a single TextBlock."""
        if not lines:
            return TextBlock(page_number=page_number)

        text_parts: list[str] = []
        for line in lines:
            stripped = line.text.strip()
            if stripped:
                _append_line(text_parts, stripped)

        text = "".join(text_parts).strip()

        # Dominant font info
        font_counter = Counter(line.font_name for line in lines)
        font_name = font_counter.most_common(1)[0][0]
        size_counter = Counter(line.font_size for line in lines)
        font_size = size_counter.most_common(1)[0][0]

        glyphs = sum(line.glyph_count for line in lines)
        bold_count = sum(line.bold_count for line in lines)
        bold = glyphs > 0 and bold_count >= BOLD_CHAR_SHARE * glyphs

        return TextBlock(
            text=text,
            x0=min(line.x0 for line in lines),
            y0=min(line.y0 for line in lines),
            x1=max(line.x1 for line in lines),
            y1=max(line.y1 for line in lines),
            font_name=font_name,
            font_size=font_size,
            bold=bold,
            page_number=page_number,
        )

    def _detect_columns(self, blocks: list[TextBlock], page_width: float) -> list[tuple[float, float]]:
        """Detect column boundaries. Returns list of (x0, x1) column ranges."""
        if not blocks or page_width <= 0:
            return [(0, page_width)]

        # Collect block left edges
        left_edges = sorted(set(round(b.x0) for b in blocks))

        if len(left_edges) <= 1:
            return [(0, page_width)]

        # Find the largest horizontal gap between block groups
        # Divide page into vertical strips and count chars density
        strip_width = page_width / 40
        strip_counts: dict[int, int] = {}
        for b in blocks:
            center_strip = int(b.center_x / strip_width)
            strip_counts[center_strip] = strip_counts.get(center_strip, 0) + len(b.text)

        # Find gap ranges with no text
        all_strips = range(40)
        gap_ranges: list[tuple[int, int]] = []
        gap_start = None

        for s in all_strips:
            if strip_counts.get(s, 0) == 0:
                if gap_start is None:
                    gap_start = s
            else:
                if gap_start is not None:
                    gap_ranges.append((gap_start, s - 1))
                    gap_start = None
        if gap_start is not None:
            gap_ranges.append((gap_start, 39))

        # Filter gaps that are wide enough to be column separators
        min_gap_strips = int(COLUMN_GAP_MIN_FRACTION * 40)
        significant_gaps = [
            (s * strip_width, (e + 1) * strip_width)
            for s, e in gap_ranges
            if (e - s + 1) >= min_gap_strips
        ]

        if not significant_gaps:
            return [(0, page_width)]

        # Build column ranges from gaps
        columns: list[tuple[float, float]] = []
        prev_end = 0.0
        for gap_start, gap_end in significant_gaps:
            if gap_start > prev_end:
                columns.append((prev_end, gap_start))
            prev_end = gap_end
        if prev_end < page_width:
            columns.append((prev_end, page_width))

        if len(columns) <= 1:
            return [(0, page_width)]

        return columns

    def _apply_reading_order(
        self,
        blocks: list[TextBlock],
        columns: list[tuple[float, float]],
        page_width: float,
    ) -> list[TextBlock]:
        """Sort blocks into logical reading order based on detected columns."""
        if len(columns) <= 1:
            # Single column: sort top-to-bottom (descending y1 in PDF coords)
            return sorted(blocks, key=lambda b: -b.y1)

        # Multi-column layout
        column_blocks: list[list[TextBlock]] = [[] for _ in columns]
        spanning: list[TextBlock] = []

        for block in blocks:
            if block.is_spanning(page_width):
                spanning.append(block)
            else:
                # Assign to column by center_x
                best_col = 0
                best_dist = float("inf")
                for i, (cx0, cx1) in enumerate(columns):
                    col_center = (cx0 + cx1) / 2
                    dist = abs(block.center_x - col_center)
                    if dist < best_dist:
                        best_dist = dist
                        best_col = i
                column_blocks[best_col].append(block)

        # Sort each column top-to-bottom
        for col in column_blocks:
            col.sort(key=lambda b: -b.y1)

        # Sort spanning blocks top-to-bottom
        spanning.sort(key=lambda b: -b.y1)

        # Merge: interleaving spanning blocks with column content
        result: list[TextBlock] = []
        col_indices = [0] * len(columns)
        span_idx = 0

        for block in spanning:
            # Flush column blocks that are above this spanning block
            for col_i, col in enumerate(column_blocks):
                while col_indices[col_i] < len(col) and col[col_indices[col_i]].y1 > block.y1:
                    result.append(col[col_indices[col_i]])
                    col_indices[col_i] += 1
            result.append(block)

        # Flush remaining column blocks (left to right, top to bottom within)
        while any(col_indices[i] < len(column_blocks[i]) for i in range(len(columns))):
            # Find the topmost remaining block across all columns
            top_block = None
            top_col = -1
            for col_i, col in enumerate(column_blocks):
                if col_indices[col_i] < len(col):
                    b = col[col_indices[col_i]]
                    if top_block is None or b.y1 > top_block.y1:
                        top_block = b
                        top_col = col_i
            if top_block is None:
                break
            result.append(top_block)
            col_indices[top_col] += 1

        return result

    def _detect_headers_footers(self, blocks: list[TextBlock], page_height: float):
        """Detect header/footer blocks based on position on the page."""
        if not blocks:
            return

        for block in blocks:
            # The whole block has to lie in the band. One that merely starts
            # there — a title, or the first rows of a full-page table — is
            # content even though its top edge touches the margin.
            if block.y0 > page_height * (1 - HEADER_ZONE):
                block.is_header = True
            if block.y1 < page_height * FOOTER_ZONE:
                footer_text = block.text.strip()
                if re.match(r"^[-—\s]*\d+[-—\s]*$", footer_text):
                    block.is_footer = True
                elif re.match(r"^\d+\s*/\s*\d+$", footer_text):
                    block.is_footer = True

    def _mark_repeated_elements(
        self,
        all_blocks: list[TextBlock],
        per_page_top: list[tuple[str, int]],
        per_page_bottom: list[tuple[str, int]],
    ):
        """Mark blocks as headers/footers if they repeat across pages."""
        if len(per_page_top) < 3:
            return

        # Check for repeated top texts
        top_texts = [t for t, _ in per_page_top]
        top_counter = Counter(top_texts)
        for text, count in top_counter.items():
            if count >= 3:
                for block in all_blocks:
                    if block.text.strip() == text:
                        block.is_header = True

        # Check for repeated bottom texts
        bottom_texts = [t for t, _ in per_page_bottom]
        bottom_counter = Counter(bottom_texts)
        for text, count in bottom_counter.items():
            if count >= 3:
                for block in all_blocks:
                    if block.text.strip() == text:
                        block.is_footer = True

    def _merge_hyphenation(self, blocks: list[TextBlock]):
        """Merge hyphenated words split across consecutive blocks."""
        i = 0
        while i < len(blocks) - 1:
            current = blocks[i]
            next_block = blocks[i + 1]
            if (
                current.text.endswith("-")
                and next_block.text
                and next_block.text[0].islower()
                and not current.is_header
                and not current.is_footer
                and not next_block.is_header
                and not next_block.is_footer
            ):
                # Remove hyphen and join
                current.text = current.text[:-1] + next_block.text
                # Expand bounding box
                current.x1 = max(current.x1, next_block.x1)
                current.y0 = min(current.y0, next_block.y0)
                blocks.pop(i + 1)
                # Don't increment i - check again in case of multi-line hyphenation
            else:
                i += 1

    @staticmethod
    def infer_heading_levels(blocks: list[TextBlock]) -> dict[int, int]:
        """Infer heading levels (1-6) from font sizes. Returns {block_index: level}."""
        if not blocks:
            return {}

        # Collect font sizes from non-header/footer blocks
        sizes = [b.font_size for b in blocks if not b.is_header and not b.is_footer]
        if not sizes:
            return {}

        # Body text = most common size
        size_counter = Counter(sizes)
        body_size = size_counter.most_common(1)[0][0]

        # Find unique sizes larger than body
        larger_sizes = sorted(set(s for s in sizes if s > body_size * 1.1), reverse=True)

        heading_map: dict[int, int] = {}
        for idx, block in enumerate(blocks):
            if block.is_header or block.is_footer:
                continue
            if block.font_size > body_size * 1.1:
                try:
                    level = larger_sizes.index(block.font_size) + 1
                except ValueError:
                    level = 6
                level = min(level, 6)
                heading_map[idx] = level

        return heading_map

    @staticmethod
    def body_size(char_sizes: Counter) -> Optional[float]:
        """The font size the running text of a document is set in.

        ``char_sizes`` counts characters per font size. The answer is the
        largest size holding at least BODY_SHARE of them, within BODY_MAX_PT.

        Not simply the most common size: dense small text — tables, reference
        lists, a second paper set in a smaller font — often outnumbers the
        running text, and every paragraph would then be "larger than body" and
        come out as a heading. Largest rather than typical, so that the failure
        is a missed heading rather than a bogus one; with a share threshold,
        because titles are large but rare; capped, because a watermark's giant
        letters can hold a large share too. None when nothing qualifies.
        """
        total = sum(char_sizes.values())
        if not total:
            return None
        return max(
            (size for size, count in char_sizes.items()
             if size <= BODY_MAX_PT and count >= BODY_SHARE * total),
            default=None,
        )

    @staticmethod
    def compute_heading_size_map(
        all_blocks: list[TextBlock], body_size: Optional[float] = None
    ) -> dict:
        """Build a document-wide ``{font_size: heading_level}`` map.

        Unlike :meth:`infer_heading_levels` (which ranks sizes *per page* and
        therefore assigns different levels to the same font size on different
        pages), this ranks the heading sizes once across the whole document so
        a given font size always maps to the same level. The single largest
        heading size is level 1; combined with the single-H1 enforcement in
        :class:`PageProcessor` this yields exactly one ``#`` title per document.

        ``body_size`` is the font size of the running text (see
        :meth:`body_size`). When it is not given it is taken as the most
        common size among the blocks, which is unreliable on pages where most
        text is not in blocks (tables).

        Returns an empty map when there are no heading-sized blocks.
        """
        # Round to 1 decimal: PDF font sizes are "nice" numbers (10, 11, 14,
        # 18, 26, ...) but pdfplumber reports them with float noise
        # (17.9999 / 18.0001), which would otherwise split one real size into
        # several spurious heading ranks.
        sizes = [
            round(b.font_size, 1)
            for b in all_blocks
            if not b.is_header and not b.is_footer
        ]
        if not sizes:
            return {}
        if body_size is None:
            body_size = Counter(sizes).most_common(1)[0][0]
        larger = sorted({s for s in sizes if s > body_size * 1.1}, reverse=True)
        # Markdown has no headings beyond level six
        return {size: min(level, 6) for level, size in enumerate(larger, 1)}
