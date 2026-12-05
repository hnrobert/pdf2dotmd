"""Table extraction from PDF pages to Markdown format."""

from __future__ import annotations

import logging
from typing import Optional

from .utils import bbox_to_pdf_coords, escape_markdown, pdf_page_height

logger = logging.getLogger(__name__)

TABLE_SETTINGS = {
    "vertical_strategy": "lines",
    "horizontal_strategy": "lines",
    "snap_tolerance": 5,
    "join_tolerance": 5,
    "edge_min_length": 10,
    "min_words_vertical": 2,
    "min_words_horizontal": 2,
}

# A ruled box with a single column is a callout, quote or figure frame, not a
# table: emitted as one, its text would turn into a 1-column table and (via the
# table mask) vanish from the prose.
MIN_TABLE_COLUMNS = 2


class TableProcessor:
    """Extract tables from PDF pages and convert to Markdown."""

    def extract_tables(
        self, page
    ) -> list[tuple[list[list[str]], tuple, list]]:
        """Extract tables from a pdfplumber page.

        Returns list of (table_data, bounding_box, cell_boxes) tuples.
        table_data is a list of rows, each row is a list of cell strings.
        bounding_box is (x0, y0, x1, y1) in PDF user space (y growing upwards),
        the same convention as TextBlock — pdfplumber's own top-origin boxes
        are converted on the way out — and cell_boxes lists the cells the same
        way. It is the cell boxes that are masked out of the prose, not the
        table's outer box: whatever lies inside the frame but outside every
        cell is not in the table, so it must stay in the text.
        """
        try:
            tables = page.find_tables(table_settings=TABLE_SETTINGS)
        except Exception as exc:
            logger.warning("Failed to find tables on page: %s", exc)
            return []

        page_height = pdf_page_height(page)
        results = []
        for table in tables:
            try:
                table_data = table.extract()
                if not table_data or all(not any(row) for row in table_data):
                    continue
                if max(len(row) for row in table_data) < MIN_TABLE_COLUMNS:
                    continue
                bbox = bbox_to_pdf_coords(table.bbox, page_height)
                # pdfplumber hands the cells out as bare boxes (older
                # releases: objects with a .bbox)
                cells = [
                    bbox_to_pdf_coords(
                        getattr(cell, "bbox", cell), page_height
                    )
                    for cell in table.cells
                ]
                normalized = self._normalize_table(table_data)
                results.append((normalized, bbox, cells))
            except Exception as exc:
                logger.warning("Failed to extract table: %s", exc)
                continue

        return results

    def format_table(self, table_data: list[list[str]]) -> list[str]:
        """Convert table data to Markdown pipe table lines."""
        if not table_data:
            return []

        rows = table_data
        header = rows[0]
        col_count = len(header)
        if col_count == 0:
            return []

        divider = ["---"] * col_count
        lines = [
            "| " + " | ".join(header) + " |",
            "| " + " | ".join(divider) + " |",
        ]

        for row in rows[1:]:
            # Pad or truncate to match header
            if len(row) < col_count:
                row = row + [""] * (col_count - len(row))
            elif len(row) > col_count:
                row = row[:col_count]
            lines.append("| " + " | ".join(row) + " |")

        return lines

    def _normalize_table(self, table_data: list[list[Optional[str]]]) -> list[list[str]]:
        """Normalize table cells: replace None with empty string, strip whitespace."""
        normalized = []
        for row in table_data:
            normalized_row = []
            for cell in row:
                if cell is None:
                    normalized_row.append("")
                else:
                    text = " ".join(str(cell).split())
                    normalized_row.append(escape_markdown(text))
            normalized.append(normalized_row)
        return normalized
