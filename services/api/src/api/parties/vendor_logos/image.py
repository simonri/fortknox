"""Turning a downloaded icon into the one thing we store: a 128 x 128 PNG (port of src/lib/vendor-logos/image.ts, with
Pillow in place of sharp and WeasyPrint's SVG renderer in place of librsvg).

The bytes are untrusted: the format is sniffed from the bytes themselves (never from the server's content type alone), an
SVG that declares entities or points outside itself is refused before it is parsed, the decoder's pixel budget is small,
and only the PNG encoded here is ever stored or served. No raw SVG leaves this module.
"""

import base64
import hashlib
import io
import struct
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal
from xml.etree import ElementTree

from api.common.zod import compile_js_regex, js_trim, js_trim_start

if TYPE_CHECKING:
  from PIL.Image import Image

# The stored size.
ICON_SIZE = 128
# The smallest source we accept: anything smaller is blurry at 40 px on a 2x screen.
MIN_SOURCE_SIZE = 96
# A source larger than this many pixels is refused before it is decoded.
_MAX_INPUT_PIXELS = 2048 * 2048

type SniffedFormat = Literal["png", "jpeg", "gif", "webp", "ico", "svg"]
type NormaliseFailure = Literal["unsupported", "too_small", "unsafe_svg", "undecodable"]

# One run of comments, not a repeated one: its lazy body reaches past a --> when it has to, so one run reads every head
# several did (a DOCTYPE between two comments included), and a head of '--><!--' has no exponentially many ways to be
# split into comments.
_SVG_HEAD = compile_js_regex(
  r"^(?:<\?xml[^>]*>\s*)?(?:<!--[\x00-\U0010ffff]*?-->\s*)?(?:<!doctype svg[^>]*>\s*)?<svg[\s>]",
  ignore_case=True,
)
_SVG_REFUSED = compile_js_regex(r"<!ENTITY|<foreignObject|@import", ignore_case=True)
_SVG_HREF = compile_js_regex(r"""(?:xlink:)?href\s*=\s*["']([^"']*)["']""", ignore_case=True)
_SVG_DATA_IMAGE = compile_js_regex(r"^data:image\/(?:png|jpeg|gif|webp);base64,", ignore_case=True)
_SVG_OUTSIDE_URL = compile_js_regex(r"""url\(\s*["']?\s*(?!#|data:image\/)[^)]""", ignore_case=True)
_SVG_LENGTH = compile_js_regex(r"^\s*([0-9]*\.?[0-9]+(?:e[+-]?[0-9]+)?)\s*(px|pt|pc|in|cm|mm|q|em|ex|)\s*$", ignore_case=True)
_VIEWBOX_SEPARATOR = compile_js_regex(r"[\s,]+")

_SVG_NS = "http://www.w3.org/2000/svg"
# CSS px per unit; em and ex at librsvg's default font size, 12 px.
_PX_PER_UNIT = {"": 1, "px": 1, "pt": 96 / 72, "pc": 16, "in": 96, "cm": 96 / 2.54, "mm": 9.6 / 2.54, "q": 2.4 / 2.54, "em": 12, "ex": 6}


def sniff_format(data: bytes) -> SniffedFormat | None:
  if data.startswith(b"\x89PNG\r\n\x1a\n"):
    return "png"
  if data.startswith(b"\xff\xd8\xff"):
    return "jpeg"
  if data.startswith((b"GIF87a", b"GIF89a")):
    return "gif"
  if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
    return "webp"
  if len(data) >= 6 and data.startswith(b"\x00\x00\x01\x00") and data[4:6] != b"\x00\x00":
    return "ico"
  head = js_trim_start(data[:1024].decode("utf-8", "replace").removeprefix("\ufeff"))
  return "svg" if _SVG_HEAD.search(head) else None


def is_safe_svg(svg: str) -> bool:
  """Whether an SVG is self-contained enough to rasterise: no DTD entities (entity expansion), no references to files or
  other hosts (an <image> or <use> pointing outside the document), no <foreignObject>."""
  if _SVG_REFUSED.search(svg) or _SVG_OUTSIDE_URL.search(svg):
    return False
  refs = (js_trim(m[1]) for m in _SVG_HREF.finditer(svg))
  return all(ref == "" or ref.startswith("#") or _SVG_DATA_IMAGE.search(ref) for ref in refs)


@dataclass(frozen=True, slots=True)
class _IcoEntry:
  width: int
  height: int
  data: bytes


def _ico_entries(ico: bytes) -> list[_IcoEntry]:
  """The entries of an ICO file whose data lies inside the file."""
  (count,) = struct.unpack_from("<H", ico, 4)
  out: list[_IcoEntry] = []
  for at in range(6, 6 + min(count, 64) * 16, 16):
    if at + 16 > len(ico):
      break
    size, offset = struct.unpack_from("<II", ico, at + 8)
    if size and offset + size <= len(ico):
      out.append(_IcoEntry(ico[at] or 256, ico[at + 1] or 256, ico[offset : offset + size]))
  return out


def _decode_ico_bmp32(bmp: bytes) -> "Image | None":
  """A 32-bit BMP entry of an ICO (a BITMAPINFOHEADER, bottom-up BGRA rows, then the AND mask). Other depths are not worth
  a decoder: at 96 px and above icons are 32-bit or PNG."""
  from PIL import Image

  if len(bmp) < 40:
    return None
  header_size, width, doubled_height, _planes, bpp, compression = struct.unpack_from("<IiiHHI", bmp, 0)
  height = abs(doubled_height) // 2
  if header_size < 40 or bpp != 32 or compression != 0 or not 0 < width <= 1024 or not 0 < height <= 1024:
    return None
  pixels = bmp[header_size : header_size + width * height * 4]
  if len(pixels) < width * height * 4:
    return None
  return Image.frombytes("RGBA", (width, height), pixels, "raw", "BGRA", 0, -1)


def _open_raster(data: bytes, sniffed: SniffedFormat) -> "Image":
  """The first frame, decoded only when it is within the pixel budget."""
  from PIL import Image

  image = Image.open(io.BytesIO(data), formats=[sniffed.upper()])
  if image.width * image.height > _MAX_INPUT_PIXELS:
    raise ValueError("Input image exceeds pixel limit")
  return image


def _largest_ico_image(ico: bytes) -> "tuple[Image, int] | None":
  """The largest usable picture in an ICO, with its width."""
  for entry in sorted(_ico_entries(ico), key=lambda e: -min(e.width, e.height)):
    if min(entry.width, entry.height) < MIN_SOURCE_SIZE:
      return None
    if sniff_format(entry.data) == "png":
      return _open_raster(entry.data, "png"), entry.width
    image = _decode_ico_bmp32(entry.data)
    if image:
      return image, image.width
  return None


def _svg_length(value: str | None) -> float | None:
  m = _SVG_LENGTH.search(value or "")
  return float(m[1]) * _PX_PER_UNIT[m[2].lower()] or None if m else None


def _svg_size(root: ElementTree.Element) -> tuple[float, float] | None:
  """The SVG's own size in CSS px: its width and height, the missing ones from its viewBox. None when it states neither."""
  width, height = _svg_length(root.get("width")), _svg_length(root.get("height"))
  if width and height:
    return width, height
  box = [float(part) for part in _VIEWBOX_SEPARATOR.split(js_trim(root.get("viewBox", ""))) if part]
  if len(box) != 4 or box[2] <= 0 or box[3] <= 0:
    return None
  ratio = box[2] / box[3]
  if width:
    return width, width / ratio
  return (height * ratio, height) if height else (box[2], box[3])


def _render_svg(root: ElementTree.Element, width: int, height: int) -> "Image":
  import pypdfium2
  from weasyprint import HTML
  from weasyprint.urls import URLFetcher

  ElementTree.register_namespace("", _SVG_NS)
  root.set("width", str(width))
  root.set("height", str(height))
  source = base64.b64encode(ElementTree.tostring(root)).decode()
  page = f"<style>@page{{margin:0;size:{width}px {height}px}}body{{margin:0}}img{{display:block;width:{width}px;height:{height}px}}</style>"
  html = f'{page}<img src="data:image/svg+xml;base64,{source}">'
  # Nothing but the document itself is ever read, whatever is_safe_svg let through.
  document = pypdfium2.PdfDocument(HTML(string=html, url_fetcher=URLFetcher(allowed_protocols=["data"])).write_pdf())
  try:
    image = document[0].render(scale=96 / 72, fill_color=(255, 255, 255, 0), rev_byteorder=True).to_pil()
  finally:
    document.close()
  # pdfium rounds the page up: the extra row or column is empty.
  return image.convert("RGBA").crop((0, 0, width, height))


def _rasterise_svg(svg: str) -> "Image":
  """Rendered at twice the stored size, whatever size the SVG declares, then scaled down by the caller."""
  root = ElementTree.fromstring(svg.encode())
  size = _svg_size(root)
  if size is None:
    # No size and no viewBox: the size is what is drawn.
    canvas = _render_svg(root, 2048, 2048)
    drawn = canvas.getchannel("A").getbbox()
    if not drawn:
      raise ValueError("nothing drawn")
    return canvas.crop(drawn)
  if size[0] * size[1] > _MAX_INPUT_PIXELS:
    raise ValueError("Input image exceeds pixel limit")
  if not root.get("viewBox"):
    root.set("viewBox", f"0 0 {size[0]} {size[1]}")
  scale = ICON_SIZE * 2 / max(size)
  return _render_svg(root, max(1, round(size[0] * scale)), max(1, round(size[1] * scale)))


def _to_rgba(image: "Image") -> "Image":
  if image.mode.startswith("I"):
    # 16-bit grey: its high byte.
    image = image.convert("I").point(lambda v: v * (1 / 256)).convert("L")
  elif image.mode in ("CMYK", "YCbCr", "LAB", "HSV"):
    image = image.convert("RGB")
  return image.convert("RGBA")


@dataclass(frozen=True, slots=True)
class NormalisedIcon:
  png: bytes
  sha256: str
  width: int | None
  """The source's width in px; None for an SVG (it has no pixels of its own)."""


def normalise_icon(data: bytes) -> NormalisedIcon | NormaliseFailure:
  """The stored form of an icon: 128 x 128 PNG, transparent background. A square source that is a tile (an apple-touch-icon
  is a brand tile, opaque or with rounded corners) fills the square, so the round chip shows the tile; a mark with mostly
  transparent space around it (an SVG glyph, a cut-out favicon) is fitted inside with a margin, so it never touches the
  chip's edge."""
  sniffed = sniff_format(data)
  if not sniffed:
    return "unsupported"
  try:
    return _normalise(data, sniffed)
  except Exception:
    return "undecodable"


def _normalise(data: bytes, sniffed: SniffedFormat) -> NormalisedIcon | NormaliseFailure:
  from PIL import Image, ImageOps, ImageStat

  width: int | None = None
  if sniffed == "svg":
    svg = data.decode("utf-8", "replace")
    if not is_safe_svg(svg):
      return "unsafe_svg"
    image = _rasterise_svg(svg)
  elif sniffed == "ico":
    picked = _largest_ico_image(data)
    if not picked:
      return "too_small"
    image, width = picked
  else:
    image = _open_raster(data, sniffed)
    width = image.width
  if width is not None and min(image.size) < MIN_SOURCE_SIZE:
    return "too_small"

  raster = _to_rgba(image)
  w, h = raster.size
  alpha = raster.getchannel("A")
  square = abs(w - h) <= max(w, h) * 0.05
  # A tile: opaque, or a raster covering at least three quarters of its square (a rounded square or a round badge with
  # transparent corners). An SVG with any transparency is a glyph however much it covers, and like any other glyph it
  # gets a margin.
  opaque = alpha.getextrema()[0] == 255
  tile = square and (opaque or (sniffed != "svg" and ImageStat.Stat(alpha).mean[0] >= 0.75 * 255))

  icon = Image.new("RGBA", (ICON_SIZE, ICON_SIZE), (0, 0, 0, 0))
  if tile:
    fitted = ImageOps.fit(raster, (ICON_SIZE, ICON_SIZE), Image.Resampling.LANCZOS)
  else:
    inner = round(ICON_SIZE * 0.75)
    scale = inner / max(w, h)
    fitted = raster.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.Resampling.LANCZOS)
  icon.paste(fitted, ((ICON_SIZE - fitted.width) // 2, (ICON_SIZE - fitted.height) // 2))
  out = io.BytesIO()
  icon.save(out, format="PNG", compress_level=9)
  png = out.getvalue()
  return NormalisedIcon(png=png, sha256=hashlib.sha256(png).hexdigest(), width=width)
