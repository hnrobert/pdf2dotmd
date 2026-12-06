"""Image extraction from PDF pages.

An embedded image is written out as its original data when that data is both
decodable here and provably what the page displays: a JPEG is copied byte for
byte, an unpacked raster is re-encoded losslessly as PNG. "Provable" is checked
against the page itself, rasterized once per page and cut down to the image's
box. The stream alone does not say whether the image is placed rotated or
mirrored, or whether its colour space and decode convention were read the way
a viewer reads them. Anything undecodable, or failing that check, is written as
that cut-out instead — so every file emitted is a valid image that looks like
the page.

A picture drawn on most pages — a logo, a watermark, a background sliced into
strips — is furniture, the image counterpart of a running header, and is left
out altogether.
"""

from __future__ import annotations

import hashlib
import io
import logging
import math
import os
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Optional

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    # The class, for annotations only: at runtime ``Image`` is the module.
    from PIL.Image import Image as PILImage  # type: ignore[import-not-found]

try:
    from pdfminer.pdftypes import resolve1  # type: ignore[import-not-found]
    from PIL import Image, ImageFilter  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    resolve1 = None  # type: ignore[assignment]
    Image = None  # type: ignore[assignment]
    ImageFilter = None  # type: ignore[assignment]

# Said wherever an image is to be extracted without Pillow
_PILLOW_REQUIRED = "Pillow is required to extract images"

# Largest embedded raster (in pixels) that is decoded. A PDF may declare any
# Width / Height, and Pillow allocates the full pixel buffer before it looks at
# how much data there actually is.
MAX_EMBEDDED_PIXELS = 64_000_000

# Resolution of what is cut from the page raster: at most MAX_RENDER_DPI and
# MAX_RENDER_PIXELS on the longest side, and never below MIN_RENDER_DPI.
MIN_RENDER_DPI = 72
MAX_RENDER_DPI = 300
MAX_RENDER_PIXELS = 4096

# Largest page raster (in pixels). Letter pages get the full MAX_RENDER_DPI,
# bigger pages proportionally less.
MAX_PAGE_RENDER_PIXELS = 25_000_000

# A candidate is compared with the page on RGB thumbnails this wide (pixels),
# lightly blurred so that the two down-samplings — one rendered small, one
# shrunk from full resolution — agree on fine detail.
VERIFY_SIZE = 128
VERIFY_BLUR = 1.5
# Pearson correlation a candidate must reach to be trusted
VERIFY_CORRELATION = 0.5

# A picture drawn on at least this many pages is a logo, a watermark or a
# background rather than content (same threshold as repeated text headers)
DECORATION_PAGES = 3

# A picture drawn at least this many times on one page is a bullet, a check
# box, a radio button: a marker, not an illustration
MARKER_COPIES = 3

# A picture shorter than this share of the page's longer side (about 12pt on
# letter paper) is an inline icon: nothing a reader of the text would miss
MIN_IMAGE_FRACTION = 0.015

_DEVICE_COMPONENTS = {
    "DeviceGray": 1,
    "CalGray": 1,
    "DeviceRGB": 3,
    "CalRGB": 3,
    "DeviceCMYK": 4,
}
_COMPONENT_MODES = {1: "L", 3: "RGB", 4: "CMYK"}
_BYTES_PER_PIXEL = {"L": 1, "P": 1, "RGB": 3, "CMYK": 4}


class ImageExtractor:
    """Extract images from PDF pages into an assets directory."""

    def __init__(self, assets_dir: str):
        self.assets_dir = assets_dir
        # Identities (see :func:`image_identity`) of the pictures that are not
        # content. The backend fills this in from :meth:`find_furniture` over
        # the whole document, before any page is rendered.
        self.furniture: set = set()
        self._image_count = 0
        # The page rasterized last, as (page, dpi, raster)
        self._raster_cache: Optional[tuple] = None
        # identity -> (markdown_path, file_bytes, extension, decoded image)
        self._saved: dict = {}

    def extract_images(
        self, page, page_number: int
    ) -> list[tuple[str, tuple[float, float, float, float]]]:
        """Extract images from a pdfplumber page.

        Returns list of (markdown_path, bounding_box) tuples, the box being
        ``(x0, y0, x1, y1)`` in PDF user space — the TextBlock convention.
        """
        results: list[tuple[str, tuple[float, float, float, float]]] = []
        try:
            images = page.images
        except Exception as exc:
            logger.warning(
                "Failed to get images from page %d: %s", page_number, exc
            )
            return results

        page_side = max(page.width, page.height)
        for img_info in images:
            self._image_count += 1
            width = img_info["x1"] - img_info["x0"]
            height = img_info["bottom"] - img_info["top"]
            is_furniture = image_identity(img_info) in self.furniture
            too_small = max(width, height) < MIN_IMAGE_FRACTION * page_side
            if too_small or is_furniture:
                continue
            path = self._save_image(
                page, page_number, self._image_count, img_info
            )
            if path:
                box = tuple(img_info[k] for k in ("x0", "y0", "x1", "y1"))
                results.append((path, box))
        return results

    @staticmethod
    def find_furniture(pages) -> set:
        """Identities of the pictures on ``pages`` that are not content.

        A picture drawn on DECORATION_PAGES or more pages is a logo, a
        watermark, a background — the image counterpart of a running header.
        One drawn MARKER_COPIES or more times on a single page is a bullet, a
        check box, a radio button.
        """
        page_counts: Counter = Counter()  # identity -> pages drawn on
        furniture: set = set()
        for page in pages:
            try:
                images = page.images
            except Exception as exc:
                logger.warning("Failed to get images from a page: %s", exc)
                continue
            counts = Counter(image_identity(img) for img in images)
            page_counts.update(counts.keys())
            furniture.update(
                identity
                for identity, copies in counts.items()
                if copies >= MARKER_COPIES
            )
        furniture.update(
            identity
            for identity, drawn_on in page_counts.items()
            if drawn_on >= DECORATION_PAGES
        )
        return furniture

    def _save_image(
        self, page, page_number: int, image_index: int, img_info: dict
    ) -> str:
        """Write one image to ``assets/``; return its Markdown path, or "".

        The original data is preferred, but only once it has been checked
        against the page (see :meth:`_matches_page`); otherwise the image's
        box is cut from the page raster. A picture already written is
        referenced, not written again.
        """
        if Image is None:
            logger.warning(
                "%s; skipping page %d", _PILLOW_REQUIRED, page_number
            )
            return ""

        identity = image_identity(img_info)
        cached = self._saved.get(identity)
        try:
            # Never raises: a candidate that cannot be checked is not used.
            embedded = self._trusted_original(page, img_info, cached)
            if embedded is None:
                rendered = self._render(page, img_info)
                if color_components(img_info) == 1:
                    rendered = rendered.convert("L")
                embedded = (encode_png(rendered), "png", rendered)
            elif cached is not None:
                # The same picture again, and this placement matches it.
                return cached[0]
            data, ext, picture = embedded
            filename = f"page{page_number:03d}_img{image_index:02d}.{ext}"
            os.makedirs(self.assets_dir, exist_ok=True)
            Path(self.assets_dir).joinpath(filename).write_bytes(data)
        except Exception as exc:
            logger.warning(
                "Failed to extract image %d on page %d: %s",
                image_index,
                page_number,
                exc,
            )
            return ""
        path = f"assets/{filename}"
        self._saved[identity] = (path, data, ext, picture)
        return path

    def _trusted_original(
        self, page, img_info: dict, cached: Optional[tuple]
    ) -> Optional[tuple]:
        """The original ``(file_bytes, extension, image)``, if it matches.

        ``cached`` is an earlier result for the same picture, used instead of
        decoding it again — but it is still checked against this placement,
        since the same picture may be drawn mirrored somewhere else.
        """
        try:
            if cached:
                embedded = cached[1:]
            else:
                embedded = decode_embedded_image(img_info)
            if embedded is None:
                return None
            if not self._matches_page(page, img_info, embedded[2]):
                logger.debug(
                    "Image on page %s differs from the page; rendering it",
                    img_info.get("page_number"),
                )
                return None
            return embedded
        except Exception as exc:
            logger.debug("Embedded image rejected (%s); rendering it", exc)
            return None

    def _matches_page(self, page, img_info: dict, candidate) -> bool:
        """Whether ``candidate`` shows what the page shows in its box."""
        if ImageFilter is None:
            raise RuntimeError(_PILLOW_REQUIRED)
        region = self._render(page, img_info, thumbnail=True)
        size = (VERIFY_SIZE, max(
            1, round(VERIFY_SIZE * region.height / region.width)))
        page_thumb = _thumbnail(region, size)
        own_thumb = _thumbnail(candidate, size)
        page_thumb = page_thumb.filter(ImageFilter.GaussianBlur(VERIFY_BLUR))
        own_thumb = own_thumb.filter(ImageFilter.GaussianBlur(VERIFY_BLUR))
        return _correlation(page_thumb, own_thumb) >= VERIFY_CORRELATION

    def _render(self, page, img_info: dict, thumbnail: bool = False):
        """The image's box of the page as a raster: what a viewer displays.

        At the page raster's resolution for a ``thumbnail``; otherwise at the
        image's own resolution, so that an unscaled image comes out 1:1.
        """
        if Image is None:
            raise RuntimeError(_PILLOW_REQUIRED)
        page_dpi, raster = self._page_raster(page)
        left = max(img_info["x0"], page.bbox[0]) - page.bbox[0]
        top = max(img_info["top"], page.bbox[1]) - page.bbox[1]
        right = min(img_info["x1"], page.bbox[2]) - page.bbox[0]
        bottom = min(img_info["bottom"], page.bbox[3]) - page.bbox[1]
        width, height = right - left, bottom - top
        if width <= 0 or height <= 0:
            raise ValueError("image has no visible area")

        # Cut the box out at the raster's own resolution, then bring it to the
        # requested size.
        cut = page_dpi / 72
        box = (
            max(0, math.floor(left * cut)),
            max(0, math.floor(top * cut)),
            min(raster.width, math.ceil(right * cut)),
            min(raster.height, math.ceil(bottom * cut)),
        )
        dpi = page_dpi
        if not thumbnail:
            src_width = (img_info.get("srcsize") or (None, None))[0]
            native = 72 * src_width / width if src_width else MAX_RENDER_DPI
            dpi = min(max(native, MIN_RENDER_DPI), page_dpi)
            dpi = min(dpi, 72 * MAX_RENDER_PIXELS / max(width, height))
        target = (max(1, round(width * dpi / 72)),
                  max(1, round(height * dpi / 72)))
        region = raster.crop(box)
        if region.size != target:
            region = region.resize(
                target, Image.Resampling.LANCZOS, reducing_gap=2.0
            )
        return region

    def _page_raster(self, page) -> tuple:
        """``(dpi, raster)``: the whole page rasterized, once per page.

        Everything is cut out of this one raster. Rendering an image's box
        through pdfplumber would rasterize the whole page again for every
        image — at whatever resolution that image's pixel count implies, which
        for a small icon means thousands of dpi.
        """
        if Image is None:
            raise RuntimeError(_PILLOW_REQUIRED)
        cached = self._raster_cache
        if cached is None or cached[0] is not page:
            area = page.width * page.height
            dpi = min(MAX_RENDER_DPI, 72 *
                      math.sqrt(MAX_PAGE_RENDER_PIXELS / area))
            raster = page.to_image(resolution=dpi).original
            if not isinstance(raster, Image.Image):
                raster = raster.to_pil()  # older pdfplumber: a pdfium bitmap
            cached = (page, dpi, raster)
            self._raster_cache = cached
        return cached[1], cached[2]


def image_identity(img_info: dict) -> tuple:
    """What makes two placements "the same picture".

    An image XObject has an object number that every placement of it shares;
    an inline image has none, so its (still compressed) bytes stand in.
    """
    stream = img_info.get("stream")
    objid = getattr(stream, "objid", None)
    if objid is None:
        raw = stream.get_rawdata() if stream is not None else b""
        return ("inline", hashlib.sha1(raw).digest())
    return ("xobject", objid, getattr(stream, "genno", 0))


def decode_embedded_image(
    img_info: dict,
) -> Optional[tuple[bytes, str, PILImage]]:
    """The image's original pixels as ``(file_bytes, extension, image)``.

    None when the encoding is not handled here. Only encodings that can be
    rebuilt without interpretation are handled: a plain JPEG is returned
    verbatim, and an unpacked raster (raw or Flate) in a device or ICC colour
    space is re-encoded losslessly as PNG. Everything else — stencils, decode
    arrays, colour keys, JPX, fax — is left to the page raster.
    """
    stream = img_info.get("stream")
    if stream is None or resolve1 is None or Image is None:
        return None
    attrs = stream.attrs
    filters = attrs.get("Filter") or []
    if not isinstance(filters, list):
        filters = [filters]
    filters = [pdf_name(f) for f in filters]
    if filters == ["DCTDecode"]:
        if _pixel_count(stream) > MAX_EMBEDDED_PIXELS:
            return None
        data = stream.get_data()
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            return data, "jpg", image
    if filters not in ([], ["FlateDecode"]):
        return None
    if attrs.get("ImageMask") or "Decode" in attrs or "Mask" in attrs:
        return None

    colorspace = resolve1(attrs.get("ColorSpace"))
    palette = None
    if _is_space(colorspace, "Indexed"):
        palette = _indexed_palette(colorspace)
        if palette is None:
            return None
        mode = "P"
    else:
        components = _color_components(colorspace)
        if components is None:
            return None
        mode = _COMPONENT_MODES[components]
    image = _from_stream(stream, mode, palette)
    if image is None:
        return None

    smask = resolve1(attrs.get("SMask"))
    if hasattr(smask, "attrs"):
        if "Matte" in smask.attrs:
            return None
        mask = _from_stream(smask, "L")
        if mask is None:
            return None
        if mask.size != image.size:
            mask = mask.resize(image.size, Image.Resampling.BILINEAR)
        image = image.convert("RGBA" if mode in ("RGB", "P") else "LA")
        image.putalpha(mask)
    if image.mode == "CMYK":
        image = image.convert("RGB")
    return encode_png(image), "png", image


def encode_png(image) -> bytes:
    """Serialize a Pillow image as PNG bytes."""
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def color_components(img_info: dict) -> Optional[int]:
    """Number of colour components of an image's colour space, if known."""
    stream = img_info.get("stream")
    if stream is None or resolve1 is None:
        return None
    colorspace = resolve1(stream.attrs.get("ColorSpace"))
    if _is_space(colorspace, "Indexed"):
        colorspace = resolve1(colorspace[1])
    return _color_components(colorspace)


def _is_space(colorspace, family: str) -> bool:
    """Whether a resolved ``/ColorSpace`` is an ``[/family ...]`` array."""
    return (
        isinstance(colorspace, list)
        and bool(colorspace)
        and pdf_name(colorspace[0]) == family
    )


def _color_components(colorspace) -> Optional[int]:
    """Component count of a resolved ``/ColorSpace``; None when unusual."""
    if resolve1 is None:
        return None
    if isinstance(colorspace, list):
        if _is_space(colorspace, "ICCBased") and len(colorspace) > 1:
            profile = resolve1(colorspace[1])
            n = None
            if hasattr(profile, "attrs"):
                n = resolve1(profile.attrs.get("N"))
            return n if n in _COMPONENT_MODES else None
        if len(colorspace) == 1:
            colorspace = colorspace[0]
    return _DEVICE_COMPONENTS.get(pdf_name(colorspace))


def _indexed_palette(colorspace: list) -> Optional[bytes]:
    """Expand an ``[/Indexed base hival lookup]`` space into an RGB palette.

    The result is the 768-byte (256 x RGB) table Pillow's ``P`` mode expects.
    """
    if resolve1 is None:
        return None
    base = _color_components(resolve1(colorspace[1]))
    lookup = resolve1(colorspace[3]) if len(colorspace) > 3 else None
    if lookup is not None and hasattr(lookup, "get_data"):
        lookup = lookup.get_data()
    if (
        base not in (1, 3)
        or not isinstance(lookup, bytes)
        or len(lookup) % base
    ):
        return None
    if base == 1:
        lookup = bytes(channel for gray in lookup for channel in (gray,) * 3)
    return lookup[:768].ljust(768, b"\0")


def _from_stream(
    stream, mode: str, palette: Optional[bytes] = None
) -> Optional[PILImage]:
    """Rebuild an image stream as a Pillow image in ``mode``.

    None if the stream does not fit what this function can build. Handles
    8-bit data of any supported mode and 1-bit grayscale. The declared size is
    checked against the limits and the actual data length *before* anything is
    allocated.
    """
    if resolve1 is None or Image is None:
        return None
    attrs = stream.attrs
    width = resolve1(attrs.get("Width"))
    height = resolve1(attrs.get("Height"))
    if not width or not height or width * height > MAX_EMBEDDED_PIXELS:
        return None
    bits = resolve1(attrs.get("BitsPerComponent", 8))
    data = stream.get_data()
    if bits == 1 and mode == "L":
        if len(data) != ((width + 7) // 8) * height:
            return None
        return Image.frombytes("1", (width, height), data).convert("L")
    if bits != 8 or len(data) != width * height * _BYTES_PER_PIXEL[mode]:
        return None
    image = Image.frombytes(mode, (width, height), data)
    if palette is not None:
        image.putpalette(palette)
    return image


def _pixel_count(stream) -> int:
    """Declared pixel count of an image stream (0 if unknown)."""
    if resolve1 is None:
        return 0
    width = resolve1(stream.attrs.get("Width"))
    height = resolve1(stream.attrs.get("Height"))
    return width * height if width and height else 0


def _thumbnail(image, size: tuple):
    """``image`` as an RGB thumbnail of ``size``, transparent areas on white.

    No letterboxing: both sides of a comparison get exactly this size, since
    padding would add a wide band of identical pixels whose variance dwarfs
    the picture's own — and a mirrored picture would still "match".
    """
    if Image is None:
        raise RuntimeError(_PILLOW_REQUIRED)
    if image.mode != "RGBA":
        image = image.convert("RGBA")
    canvas = Image.new("RGBA", image.size, (255, 255, 255, 255))
    canvas.alpha_composite(image)
    return canvas.convert("RGB").resize(
        size, Image.Resampling.LANCZOS, reducing_gap=2.0
    )


def _correlation(a, b) -> float:
    """Pearson correlation of two same-sized RGB images, over all channels.

    Colour counts: two regions that differ only in hue look alike in gray.
    Two flat images count as perfectly correlated (there is nothing that could
    differ), a flat image against a structured one as not correlated at all.
    """
    covariance = variance_a = variance_b = 0.0
    for channel in range(3):
        pa = a.getchannel(channel).tobytes()
        pb = b.getchannel(channel).tobytes()
        n = min(len(pa), len(pb))
        if n == 0:
            continue
        mean_a, mean_b = sum(pa) / n, sum(pb) / n
        da = [x - mean_a for x in pa]
        db = [y - mean_b for y in pb]
        covariance += sum(x * y for x, y in zip(da, db))
        variance_a += sum(x * x for x in da)
        variance_b += sum(y * y for y in db)
    if variance_a == 0 or variance_b == 0:
        return 1.0 if variance_a == variance_b else 0.0
    return covariance / math.sqrt(variance_a * variance_b)


def pdf_name(value) -> str:
    """``/DeviceRGB`` -> ``DeviceRGB``; "" for anything that is not a PDF name.

    pdfminer exposes a name's text as ``bytes`` in older releases and ``str``
    in newer ones, so both spellings are accepted.
    """
    name = getattr(value, "name", None)
    if isinstance(name, bytes):
        name = name.decode("latin-1")
    if isinstance(name, str):
        return name.strip("'/")
    return ""
