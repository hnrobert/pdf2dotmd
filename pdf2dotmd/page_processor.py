"""Page-level processing: convert analyzed PDF page layout to Markdown lines."""

from __future__ import annotations

import logging
from typing import Optional

from .image_extractor import ImageExtractor
from .layout_analyzer import LayoutAnalyzer
from .table_processor import TableProcessor
from .text_block import TextBlock
from .utils import escape_markdown, is_scattered_letters

logger = logging.getLogger(__name__)


class PageProcessor:
    """Convert one PDF page into Markdown lines."""

    def __init__(
        self,
        layout_analyzer: LayoutAnalyzer,
        table_processor: TableProcessor,
        image_extractor: Optional[ImageExtractor],
        ignore_images: bool = False,
    ):
        self.layout_analyzer = layout_analyzer
        self.table_processor = table_processor
        self.image_extractor = image_extractor
        self.ignore_images = ignore_images
        # Document-wide heading context (set by the backend before rendering).
        # When set, heading levels come from this map instead of per-page
        # inference, and at most one H1 is emitted across the whole document.
        self._heading_size_map: Optional[dict] = None
        self._h1_emitted: bool = False

    def set_heading_context(self, heading_size_map: dict) -> None:
        """Install a document-wide ``{font_size: level}`` map (from
        :meth:`LayoutAnalyzer.compute_heading_size_map`) and reset the
        single-H1 guard. When set, per-page heading inference is bypassed."""
        self._heading_size_map = heading_size_map or None
        self._h1_emitted = False

    def _levels_from_map(self, blocks: list[TextBlock]) -> dict[int, int]:
        """Heading levels from the document-wide size map, guaranteeing a
        single H1: the first level-1 block wins, any later ones are demoted."""
        if not self._heading_size_map:
            return {}
        levels: dict[int, int] = {}
        for idx, block in enumerate(blocks):
            if block.is_header or block.is_footer:
                continue
            level = self._heading_size_map.get(round(block.font_size, 1))
            if level is None:
                continue
            if level == 1:
                if self._h1_emitted:
                    level = 2
                else:
                    self._h1_emitted = True
            levels[idx] = level
        return levels

    def process_page(
        self,
        page,
        page_number: int,
        blocks: Optional[list[TextBlock]] = None,
        tables: Optional[list] = None,
    ) -> list[str]:
        """Process a pdfplumber page and return Markdown lines.

        ``blocks`` and ``tables`` may be supplied pre-computed by the caller
        (``LayoutAnalyzer.analyze`` / ``TableProcessor.extract_tables`` output)
        so nothing is analysed twice; whatever is missing is computed here.
        """
        if tables is None:
            tables = self.table_processor.extract_tables(page)

        # Analyze layout to get ordered text blocks (unless caller passed
        # them). Text inside the tables is masked out first, so it is emitted
        # once — as table cells — instead of leaking into the prose as well.
        if blocks is None:
            cells = [box for _, _, cell_boxes in tables for box in cell_boxes]
            blocks = self.layout_analyzer.analyze(
                page, page_number, exclude_bboxes=cells
            )

        # Every element carries the y of its top edge so they can be merged
        # into one reading order. Blocks, table boxes and image boxes all use
        # PDF user space here (y growing upwards), where "higher on the page"
        # is a larger y.
        # (top edge, kind, lines)
        elements: list[tuple[float, int, list[str]]] = []

        for table_data, bbox, _ in tables:
            formatted = self.table_processor.format_table(table_data)
            if formatted:
                elements.append((bbox[3], 1, [*formatted, ""]))

        # Extract images (if not ignored)
        if not self.ignore_images and self.image_extractor:
            images = self.image_extractor.extract_images(page, page_number)
            for img_path, bbox in images:
                elements.append((bbox[3], 2, [f"![image]({img_path})", ""]))

        # Infer heading levels: prefer the document-wide size map (consistent
        # across pages, single H1) when the backend installed one; otherwise
        # fall back to per-page inference.
        if self._heading_size_map is not None:
            heading_levels = self._levels_from_map(blocks)
        else:
            heading_levels = LayoutAnalyzer.infer_heading_levels(blocks)

        for idx, block in enumerate(blocks):
            if block.is_header or block.is_footer:
                continue
            block_lines = self._block_to_markdown(block, idx, heading_levels)
            if block_lines:
                elements.append((block.y1, 0, block_lines))

        if not elements:
            return ["<!-- empty page -->"]

        elements.sort(key=lambda e: -e[0])

        lines: list[str] = []
        for _, _, content_lines in elements:
            lines.extend(content_lines)

        return lines

    def _block_to_markdown(
        self,
        block: TextBlock,
        block_idx: int,
        heading_levels: dict[int, int],
    ) -> list[str]:
        """Convert a single TextBlock to Markdown lines."""
        text = block.text.strip()
        if not text:
            return []

        # Check if this is a heading
        level = heading_levels.get(block_idx, 0)
        if level > 0 and is_scattered_letters(text):
            level = 0  # watermark remnants in a large font, not a heading
        if level > 0:
            prefix = "#" * level
            return [f"{prefix} {escape_markdown(text)}", ""]

        # Bold text
        if block.bold:
            return [f"**{escape_markdown(text)}**", ""]

        # Regular paragraph
        return [escape_markdown(text), ""]
