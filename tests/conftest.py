"""Shared fixtures: convert a PDF built on the fly, into its own tmp folder."""

import sys
from pathlib import Path

import pytest

from pdf2dotmd.converter import PdfToMarkdownConverter

sys.path.insert(0, str(Path(__file__).parent))  # makes pdf_builder importable


@pytest.fixture
def convert(tmp_path):
    """Build a PDF from page specs and convert it.

    Returns ``(markdown, folder)``, where ``folder`` holds the ``assets/``
    directory, if any.
    """

    def _convert(*pages, ignore_images=False):
        import pdf_builder

        pdf_path = tmp_path / "input.pdf"
        pdf_builder.build_pdf(pdf_path, pages)
        out = tmp_path / "out" / "input.md"
        markdown = PdfToMarkdownConverter().convert_file(
            str(pdf_path), output_path=str(out), ignore_images=ignore_images
        )
        return markdown, out.parent

    return _convert
