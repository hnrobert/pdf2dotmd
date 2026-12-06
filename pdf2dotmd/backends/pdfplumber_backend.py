"""pdfplumber-based conversion backend (the default, lightweight backend).

This is the original pdf2dotmd pipeline — pure heuristic layout analysis with
no external models and no OCR. It is always available because ``pdfplumber``
is the sole core dependency.
"""

from __future__ import annotations

import logging
from collections import Counter

try:
    import pdfplumber  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    pdfplumber = None  # type: ignore[assignment]

from ..image_extractor import ImageExtractor
from ..layout_analyzer import LayoutAnalyzer
from ..page_processor import PageProcessor
from ..table_processor import TableProcessor
from ..utils import clean_markdown_content, parse_page_range, sanitize_markdown
from .base import BackendResult, ConversionContext

logger = logging.getLogger(__name__)


class PdfPlumberBackend:
    """Convert PDFs to Markdown using pdfplumber + heuristic layout analysis."""

    name = "pdfplumber"

    @staticmethod
    def is_available() -> bool:
        return pdfplumber is not None

    def convert(self, ctx: ConversionContext) -> BackendResult:
        if pdfplumber is None:
            raise RuntimeError(
                "Missing required dependency 'pdfplumber'. "
                "Please run: pip install pdfplumber"
            )

        layout_analyzer = LayoutAnalyzer()
        table_processor = TableProcessor()
        image_extractor = (
            ImageExtractor(ctx.assets_dir)
            if not ctx.ignore_images and ctx.assets_dir
            else None
        )
        page_processor = PageProcessor(
            layout_analyzer=layout_analyzer,
            table_processor=table_processor,
            image_extractor=image_extractor,
            ignore_images=ctx.ignore_images,
        )

        output_lines: list[str] = []

        with pdfplumber.open(ctx.input_path) as pdf:
            total_pages = len(pdf.pages)

            if total_pages == 0:
                logger.warning("PDF has no pages: %s", ctx.input_path)
                return BackendResult(markdown="\n")

            if ctx.pages:
                page_indices = parse_page_range(ctx.pages, total_pages)
                if not page_indices:
                    raise ValueError(
                        f"No valid pages in range '{ctx.pages}' (total: {total_pages})"
                    )
            else:
                page_indices = list(range(total_pages))

            # Check whether the PDF has any extractable text on selected pages.
            has_text = False
            for idx in page_indices:
                if pdf.pages[idx].chars:
                    has_text = True
                    break
            if not has_text:
                logger.warning(
                    "PDF has no extractable text on the selected pages "
                    "(possibly scanned); output may be empty."
                )

            # Two-phase rendering: analyze every selected page once (caching
            # the blocks and tables), build document-wide context — a
            # heading-size map, so a given font size maps to the same heading
            # level on every page, and the pictures that turn out to be page
            # furniture — then render each page from its cached results.
            cached: list[tuple] = []  # (page, page_number, blocks, tables)
            all_blocks: list = []
            char_sizes: Counter = Counter()  # characters per font size
            for idx in page_indices:
                page = pdf.pages[idx]
                page_number = idx + 1
                char_sizes.update(round(c["size"], 1) for c in page.chars)
                tables = table_processor.extract_tables(page)
                cells = [
                    box for _, _, cell_boxes in tables for box in cell_boxes
                ]
                blocks = layout_analyzer.analyze(
                    page, page_number, exclude_bboxes=cells
                )
                cached.append((page, page_number, blocks, tables))
                all_blocks.extend(blocks)

            body_size = LayoutAnalyzer.body_size(char_sizes)
            page_processor.set_heading_context(
                LayoutAnalyzer.compute_heading_size_map(
                    all_blocks, body_size=body_size
                )
            )

            if image_extractor is not None:
                image_extractor.furniture = ImageExtractor.find_furniture(
                    page for page, _, _, _ in cached
                )

            for page, page_number, blocks, tables in cached:
                logger.debug("Rendering page %d/%d", page_number, total_pages)
                page_lines = page_processor.process_page(
                    page, page_number, blocks=blocks, tables=tables
                )
                output_lines.extend(page_lines)

        markdown_content = sanitize_markdown(clean_markdown_content(output_lines))
        return BackendResult(markdown=markdown_content)
