"""Image extraction: original data when it matches the page, else rendered."""

import io
import re
from pathlib import Path

import pdfplumber
import pytest
from pdf_builder import SharedImage, build_pdf, place_image, text
from PIL import Image

from pdf2dotmd.image_extractor import (MAX_RENDER_DPI, ImageExtractor,
                                       _correlation)


def _rgb(*pixels):
    return bytes(channel for pixel in pixels for channel in pixel)


# 8x4: red beside green; the bottom half is transparent through the mask
RED_GREEN = _rgb(*([(255, 0, 0)] * 4 + [(0, 160, 0)] * 4) * 4)
HALF_MASK = bytes([255] * 16 + [0] * 16)
PICTURE = {"width": 8, "height": 4, "pixels": RED_GREEN}


def _image_page(content, image):
    return {"content": content, "images": {"/Im1": image}}


def _asset(markdown):
    """The assets path of the single image reference in ``markdown``."""
    start = markdown.index("![image](") + len("![image](")
    return markdown[start:markdown.index(")", start)]


def _references(markdown):
    return re.findall(r"!\[image\]\((assets/[^)]+)\)", markdown)


# --- original data ------------------------------------------------

def test_flate_image_with_soft_mask_is_copied_losslessly(convert):
    page = _image_page(
        place_image("/Im1", 100, 300, 200, 100),
        {"width": 8, "height": 4, "pixels": RED_GREEN, "smask": HALF_MASK},
    )
    markdown, folder = convert(page)
    assert _asset(markdown) == "assets/page001_img01.png"
    with Image.open(folder / _asset(markdown)) as image:
        assert (image.size, image.mode) == ((8, 4), "RGBA")
        assert image.getpixel((1, 0)) == (255, 0, 0, 255)
        assert image.getpixel((6, 0)) == (0, 160, 0, 255)
        assert image.getpixel((1, 3)) == (255, 0, 0, 0)


def test_jpeg_is_copied_byte_for_byte(convert):
    picture = Image.linear_gradient("L").resize((48, 32)).convert("RGB")
    buffer = io.BytesIO()
    picture.save(buffer, format="JPEG", quality=90)
    jpeg = buffer.getvalue()
    page = _image_page(
        place_image("/Im1", 100, 300, 240, 160),
        {"width": 48, "height": 32, "pixels": jpeg, "encode": False,
         "extra": "/Filter /DCTDecode"},
    )
    markdown, folder = convert(page)
    assert _asset(markdown) == "assets/page001_img01.jpg"
    assert (folder / _asset(markdown)).read_bytes() == jpeg


def test_same_picture_is_written_once(convert):
    # One XObject placed twice: referenced twice, decoded and written once.
    icon = SharedImage(width=8, height=4, pixels=RED_GREEN)
    content = text(72, 700, "First mention.")
    content += place_image("/Icon", 100, 650, 80, 40)
    content += text(72, 600, "Second mention.")
    content += place_image("/Icon", 100, 550, 80, 40)
    markdown, folder = convert({"content": content, "images": {"/Icon": icon}})
    refs = _references(markdown)
    assert len(refs) == 2 and refs[0] == refs[1]
    written = sorted(p.name for p in (folder / "assets").iterdir())
    assert written == [Path(refs[0]).name]


# --- page raster --------------------------------------------------

def test_upside_down_placement_is_rendered_not_copied(convert):
    # Stored white above black, but drawn with a flipped matrix: the page shows
    # black on top, and so must the output — the stored pixels would be wrong.
    white_above_black = bytes([255] * 16 + [0] * 16)
    page = _image_page(
        "q 80 0 0 -40 100 300 cm /Im1 Do Q\n",
        {"width": 8, "height": 4, "pixels": white_above_black,
         "colorspace": "/DeviceGray"},
    )
    markdown, folder = convert(page)
    with Image.open(folder / _asset(markdown)) as image:
        top = image.getpixel((image.width // 2, 1))
        bottom = image.getpixel((image.width // 2, image.height - 2))
    assert isinstance(top, int) and isinstance(bottom, int)  # grayscale
    assert top < 64 < bottom


@pytest.mark.parametrize("rotate", [90, 180, 270])
def test_rotated_page(tmp_path, rotate):
    # Box coordinates and page raster must agree whichever way the page is
    # turned: the output has to match what pdfplumber shows for the box.
    pdf_path = tmp_path / f"rotated-{rotate}.pdf"
    build_pdf(pdf_path, [{
        "content": place_image("/Im1", 100, 300, 160, 80),
        "images": {"/Im1": PICTURE},
        "rotate": rotate,
    }])
    with pdfplumber.open(pdf_path) as pdf:
        page = pdf.pages[0]
        extractor = ImageExtractor(str(tmp_path / "assets"))
        ((path, _),) = extractor.extract_images(page, 1)
        box = tuple(page.images[0][k] for k in ("x0", "top", "x1", "bottom"))
        shown = page.crop(box).to_image(resolution=72).original.convert("RGB")
    with Image.open(tmp_path / "assets" / Path(path).name) as image:
        ours = image.convert("RGB")
    assert _correlation(ours, shown.resize(ours.size)) > 0.9


def test_stencil_mask_is_still_written(convert):
    # A 1-bit ImageMask painted with the fill colour cannot be decoded from its
    # samples; it is rendered instead of being dropped.
    page = _image_page(
        "0 0 0 rg " + place_image("/Im1", 100, 300, 80, 40),
        {"width": 8, "height": 4, "pixels": bytes([0b10101010] * 4),
         "colorspace": None,
         "extra": "/ImageMask true /BitsPerComponent 1"},
    )
    markdown, folder = convert(page)
    with Image.open(folder / _asset(markdown)) as image:
        image.load()


def test_page_raster_resolution_is_capped(tmp_path):
    # A few points wide icon implies thousands of dpi if its pixel count set
    # the resolution — and pdfplumber rasterizes the whole page at that.
    pdf_path = tmp_path / "tiny.pdf"
    build_pdf(pdf_path, [{
        "content": place_image("/Im1", 300, 400, 4, 2),
        "images": {"/Im1": {"width": 8, "height": 4, "pixels": RED_GREEN}},
    }])
    with pdfplumber.open(pdf_path) as pdf:
        dpi, raster = ImageExtractor("unused")._page_raster(pdf.pages[0])
    assert dpi <= MAX_RENDER_DPI
    assert raster.width == round(612 * dpi / 72)


# --- what counts as content ---------------------------------------

def test_picture_on_every_page_is_furniture(convert):
    # A logo on each of three pages is the image counterpart of a running
    # header; the illustration that appears once is content.
    logo = SharedImage(width=8, height=4, pixels=RED_GREEN)
    pages = []
    for number in (1, 2, 3):
        content = text(72, 700, f"Page {number} text.")
        content += place_image("/Logo", 500, 720, 60, 30)
        images: dict = {"/Logo": logo}
        if number == 2:
            images["/Chart"] = {"width": 8, "height": 4, "pixels": RED_GREEN}
            content += place_image("/Chart", 100, 400, 200, 100)
        pages.append({"content": content, "images": images})
    markdown, _ = convert(*pages)
    refs = _references(markdown)
    assert len(refs) == 1 and refs[0].startswith("assets/page002_")
    assert "Page 1 text." in markdown and "Page 3 text." in markdown


def test_marker_repeated_on_a_page_is_furniture(convert):
    # Three radio buttons and one illustration on a page: a picture drawn
    # again and again is a marker; only the illustration is content.
    button = SharedImage(width=8, height=4, pixels=RED_GREEN)
    content = text(72, 700, "Choose one:")
    for y in (650, 630, 610):
        content += place_image("/Button", 100, y, 60, 30)
    content += place_image("/Chart", 200, 400, 200, 100)
    page = {
        "content": content,
        "images": {"/Button": button, "/Chart": PICTURE},
    }
    markdown, _ = convert(page)
    assert len(_references(markdown)) == 1
    assert "Choose one:" in markdown


def test_inline_icon_is_not_an_illustration(convert):
    # Smaller than a line of body text (10pt across a 792pt page): an icon.
    content = place_image("/Icon", 100, 650, 10, 5)
    content += place_image("/Figure", 100, 400, 200, 100)
    images = {"/Icon": PICTURE, "/Figure": PICTURE}
    page = {"content": content, "images": images}
    markdown, _ = convert(page)
    assert len(_references(markdown)) == 1


def test_image_sits_between_its_neighbours(convert):
    content = text(72, 700, "Paragraph above the picture.")
    content += place_image("/Im1", 100, 400, 200, 100)
    content += text(72, 350, "Caption below the picture.")
    page = _image_page(content, {"width": 8, "height": 4, "pixels": RED_GREEN})
    markdown, _ = convert(page)
    above = markdown.index("Paragraph above the picture.")
    picture = markdown.index("![image](")
    below = markdown.index("Caption below the picture.")
    assert above < picture < below


def test_images_can_be_ignored(convert):
    page = _image_page(
        place_image("/Im1", 100, 300, 200, 100),
        {"width": 8, "height": 4, "pixels": RED_GREEN},
    )
    markdown, folder = convert(page, ignore_images=True)
    assert "![" not in markdown
    assert not (folder / "assets").exists()
