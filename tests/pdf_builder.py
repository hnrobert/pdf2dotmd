"""Minimal hand-rolled PDF writer for the test-suite.

Just enough of the format to lay out text, ruling lines and embedded images
exactly where a test needs them, without a third-party generator: pages carry a
content stream, the fonts they use (standard Type 1, so pdfminer knows the
metrics) and their image XObjects.
"""

import zlib
from typing import Optional

PAGE_SIZE = (612, 792)  # US letter, points


class SharedImage:
    """An image XObject placed on several pages: one object, many placements.

    Takes the same attributes as ``image``. What a logo or a watermark is in a
    real document — unlike two identical-looking images, which are two objects.
    """

    def __init__(self, **spec):
        self.spec = spec
        # Object number, assigned when first written
        self.number: Optional[int] = None


def build_pdf(path, pages):
    """Write ``pages`` to ``path``. Each page is a dict with:

    ``content`` — content-stream operators (str)
    ``fonts``   — ``{"/F1": "Helvetica", "/F2": "Helvetica-Bold", ...}``
    ``images``  — ``{"/Im1": {width, height, pixels, ...}}`` (see ``image``)
    ``size``    — page size in points (default US letter)
    ``rotate``  — value for ``/Rotate`` (0, 90, 180 or 270)
    """
    objects = []  # object bodies, index = object number - 1
    catalog, pages_id = _reserve(objects, 2)
    kids = []
    for spec in pages:
        defaults = {"/F1": "Helvetica"}
        fonts = {
            name: _font(objects, base)
            for name, base in spec.get("fonts", defaults).items()
        }
        images = {name: _image_object(objects, img)
                  for name, img in spec.get("images", {}).items()}
        content_id = _stream(objects, "", spec["content"].encode("latin-1"))
        resources = [f"/Font << {_refs(fonts)} >>"]
        if images:
            resources.append(f"/XObject << {_refs(images)} >>")
        width, height = spec.get("size", PAGE_SIZE)
        kids.append(_add(
            objects,
            (
                f"<< /Type /Page /Parent {pages_id} 0 R "
                f"/MediaBox [0 0 {width} {height}] "
                + (f"/Rotate {spec['rotate']} " if spec.get("rotate") else "")
                +
                f"/Resources << {' '.join(resources)} >> "
                f"/Contents {content_id} 0 R >>"
            ).encode(),
        ))
    objects[catalog - 1] = (
        f"<< /Type /Catalog /Pages {pages_id} 0 R >>"
    ).encode()
    objects[pages_id - 1] = (
        f"<< /Type /Pages /Kids [{_refs(kids)}] /Count {len(kids)} >>"
    ).encode()

    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(offsets) + 1}\n0000000000 65535 f \n".encode()
    out += "".join(f"{offset:010d} 00000 n \n" for offset in offsets).encode()
    out += (
        f"trailer\n<< /Size {len(offsets) + 1} /Root {catalog} 0 R >>\n"
        f"startxref\n{xref}\n%%EOF\n"
    ).encode()
    with open(path, "wb") as fh:
        fh.write(bytes(out))


def image(
    objects,
    width,
    height,
    pixels,
    colorspace="/DeviceRGB",
    extra="",
    smask=None,
    encode=True,
):
    """Add an image XObject and return its object number.

    ``pixels`` are the raw samples (8 bits per component, unless ``extra`` says
    otherwise); ``smask`` the raw samples of a same-layout soft mask.
    ``encode=False`` stores the bytes as given (for a pre-compressed JPEG).
    """
    entries = f"/Type /XObject /Subtype /Image /Width {width} "
    entries += f"/Height {height} "
    if colorspace:
        entries += f"/ColorSpace {colorspace} /BitsPerComponent 8 "
    entries += extra
    if encode:
        entries += " /Filter /FlateDecode"
        pixels = zlib.compress(pixels)
    if smask is not None:
        mask = image(
            objects, width, height, smask, colorspace="/DeviceGray"
        )
        entries += f" /SMask {mask} 0 R"
    return _stream(objects, entries, pixels)


def _image_object(objects, spec):
    """Object number of an image spec: a new XObject, or a shared one."""
    if isinstance(spec, SharedImage):
        if spec.number is None:
            spec.number = image(objects, **spec.spec)
        return spec.number
    return image(objects, **spec)


def text(x, y, string, font="/F1", size: float = 12):
    """Content-stream snippet drawing ``string``, baseline at (x, y)."""
    return (
        f"BT {font} {size} Tf 1 0 0 1 {x} {y} Tm ({_literal(string)}) Tj ET\n"
    )


def text_lines(x, y, lines, pitch, font="/F1", size=12):
    """Draw ``lines`` one under the other, baselines ``pitch`` points apart."""
    first = _literal(lines[0])
    head = f"BT {font} {size} Tf 1 0 0 1 {x} {y} Tm ({first}) Tj\n"
    tail = ""
    for line in lines[1:]:
        tail += f"0 {-pitch} Td ({_literal(line)}) Tj\n"
    return head + tail + "ET\n"


def ruled_box(x0, y0, x1, y1, columns=1, rows=1):
    """Stroke a grid over (x0, y0)-(x1, y1), ``columns`` by ``rows``."""
    ops = []
    for i in range(rows + 1):
        y = y0 + (y1 - y0) * i / rows
        ops.append(f"{x0} {y} m {x1} {y} l S ")
    for i in range(columns + 1):
        x = x0 + (x1 - x0) * i / columns
        ops.append(f"{x} {y0} m {x} {y1} l S ")
    return "".join(ops) + "\n"


def place_image(name, x, y, width, height):
    """Draw image ``name`` into the box (x, y, x + width, y + height)."""
    return f"q {width} 0 0 {height} {x} {y} cm /{name} Do Q\n"


def _literal(string):
    """Escape a Python string into the body of a PDF literal string."""
    return (
        string.replace("\\", "\\\\")
        .replace("(", "\\(")
        .replace(")", "\\)")
    )


def _refs(numbered):
    """References: ``3 0 R`` for a list, ``/F1 3 0 R`` for a dict."""
    if isinstance(numbered, dict):
        pairs = [f"{name} {number} 0 R" for name, number in numbered.items()]
    else:
        pairs = [f"{number} 0 R" for number in numbered]
    return " ".join(pairs)


def _reserve(objects, count):
    objects.extend([b""] * count)
    return len(objects) - count + 1, len(objects)


def _add(objects, body):
    objects.append(body)
    return len(objects)


def _stream(objects, entries, data):
    header = f"<< {entries} /Length {len(data)} >>\nstream\n".encode()
    return _add(objects, header + data + b"\nendstream")


def _font(objects, base_font):
    return _add(
        objects,
        (
            f"<< /Type /Font /Subtype /Type1 /BaseFont /{base_font} "
            f"/Encoding /WinAnsiEncoding >>"
        ).encode(),
    )
