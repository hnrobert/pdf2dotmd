# pdf2dotmd

A Python CLI tool that converts PDF files to Markdown format with intelligent layout analysis.

## Features

- **Layout-aware text extraction** — reconstructs logical reading order from PDF spatial data, inferring word breaks from character spacing where the PDF carries no space characters (TeX and other typesetters emit none)
- **Multi-column detection** — handles two-column and multi-column layouts
- **Table extraction** — converts PDF tables to Markdown pipe tables
- **Heading inference** — detects headings from font size hierarchy
- **Header/footer filtering** — automatically removes repeated page headers and footers
- **Image extraction** — writes each picture to an `assets/` directory as its original data (a JPEG byte for byte) or, where that cannot be trusted, as a rendering of its place on the page; logos, watermarks and other page furniture are left out
- **Ignore images mode** — `--ignore-images` flag for text-only output
- **Page range selection** — convert specific pages only
- **Batch conversion** — process multiple PDF files with wildcards

## Installation

```bash
pip install pdf2dotmd
```

## Usage

```bash
# Output to stdout
pdf2dotmd input.pdf

# Output to file
pdf2dotmd input.pdf -o output.md

# Skip images, output single Markdown file
pdf2dotmd input.pdf --ignore-images

# Batch conversion
pdf2dotmd *.pdf -o output_dir/

# Convert only specific pages
pdf2dotmd input.pdf -p 1-3
pdf2dotmd input.pdf -p 1-5,8,10-12

# Verbose logging
pdf2dotmd input.pdf -v
```

## Backends & Plugins

The default install is lightweight (pdfplumber only) and converts **born-digital**
PDFs. For **scanned PDFs (OCR)**, **complex layouts**, and **borderless/complex
tables**, install the optional [docling](https://github.com/docling-project/docling)
backend (TableFormer + DocLayNet + OCR). It requires **Python >=3.10**.

```bash
# List available and installed backends
pdf2dotmd plugin list

# Install the docling backend (runs pip install pdf2dotmd[docling])
pdf2dotmd plugin install docling

# Show details / uninstall
pdf2dotmd plugin info docling
pdf2dotmd plugin uninstall docling
```

Once installed, choose a backend explicitly or let `auto` pick:

```bash
# Use docling directly
pdf2dotmd scanned.pdf --backend docling -o out.md

# auto (default): born-digital PDFs use pdfplumber; scanned PDFs use docling
pdf2dotmd document.pdf -o out.md
```

Third-party packages can register their own backend via the
`pdf2dotmd.backends` entry-point group — they appear in `plugin list`
automatically.

## How It Works

1. **Character extraction** — uses [pdfplumber](https://github.com/jsvine/pdfplumber) to extract individual characters with position data
2. **Line grouping** — clusters characters into text lines by y-coordinate proximity; characters more than ~0.12em apart are separate words, ligatures are spelled out
3. **Block formation** — groups lines into paragraphs: a new block starts at a font-size change or at more leading than the document's usual line pitch, and line-end hyphenation is undone
4. **Column detection** — identifies multi-column layouts by analyzing horizontal text density gaps
5. **Reading order** — sorts blocks top-to-bottom, left-to-right, handling spanning titles
6. **Header/footer removal** — drops text that sits wholly inside the top or bottom margin band
7. **Heading inference** — maps font sizes to heading levels (H1-H6); the body size is the largest font that holds at least 15% of all characters (up to 24pt), so dense small text cannot turn every paragraph into a heading
8. **Image extraction** — rasterizes a page once, cuts each picture's box out of it and keeps the original image data only when a thumbnail of it matches that cut-out (so a rotated, mirrored or oddly decoded picture is never written wrong); a picture repeated across pages or many times on one page is furniture, not content

## Limitations

- **Scanned PDFs (default backend)** — the default pdfplumber backend has no OCR;
  scanned/image-only PDFs produce empty output. Install the docling backend
  (`pdf2dotmd plugin install docling`, Python >=3.10) to add OCR.
- **Encrypted PDFs** — password-protected PDFs are not supported
- **Complex layouts** — the default backend may not parse highly irregular
  layouts perfectly; the docling backend handles these better
- **Decorative backgrounds** — pictures that are unique on every page (a
  watermark sliced into strips, a tiled page background) are not recognised as
  furniture and are written out; use `--ignore-images` for such documents
- **Lists** — list items are not rebuilt as Markdown lists; they come out as
  paragraphs carrying the marker (`•`, `–`) as text

## Development

The test-suite builds small PDFs on the fly (no fixtures) and needs `pytest`:

```bash
pip install -e .[test]
pytest
```

## License

MIT
