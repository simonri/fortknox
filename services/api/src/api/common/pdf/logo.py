"""A company logo made drawable in a PDF, for every PDF the company issues (its invoices, and the self-billing
invoices it issues in a supplier's name). Port of lib/pdf/logo.ts (platform.api.10).

Why the logo needs resolving (issue #772: "Logotyp kommer inte med på fakturor"): the logo upload route and the
`logos` bucket accept SVG and WebP, which Accounted's react-pdf could not decode and silently dropped. The stored logo
is fetched and re-encoded to a PNG data URL (Pillow in place of sharp; an SVG is rasterised alone by WeasyPrint's
renderer at sharp's 288 dpi), so it renders whatever the uploaded format and the render never depends on a remote
fetch succeeding.

The stored value is tenant-controlled input this server fetches: it goes through safe_fetch (public address only, no
redirects) unless it sits on the deployment's own storage origin (FORTKNOX_API_BASE_URL, Accounted's
NEXT_PUBLIC_SUPABASE_URL, RULINGS 7).
"""

import base64
import io
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

import anyio

from api.common.abort import AbortSignal
from api.common.js_regex import js_re
from api.common.logger import create_logger
from api.common.safe_fetch import SafeFetchOptions, is_unsafe_url_error, read_body_with_cap, safe_fetch
from api.common.whatwg_url import url_origin
from api.common.zod import js_trim_start
from api.invoices.pdf_parts import LOGO_UPLOAD_MAX_BYTES
from api.settings import settings

if TYPE_CHECKING:
  from PIL.Image import Image as PILImage

logo_log = create_logger("invoice.logo")

# A company's logo is reused across every invoice render, twice per send (preflight and final render) and once per
# invoice in recurring/batch loops, so the re-encoded result is cached by logo URL. Only successes are cached (with a
# short TTL): a transient fetch blip is retried on the next render. Bounded so a long-lived process doesn't grow it.
LOGO_CACHE_TTL_S = 5 * 60
LOGO_CACHE_MAX = 50
_logo_data_url_cache: dict[str, tuple[str, float]] = {}

# The invoice draws the logo at up to 240pt by 80pt, so 600px keeps it crisp while bounding the embedded payload.
LOGO_MAX_PX = 600

# Bound the logo fetch so a slow or oversized response can't hang or balloon a render.
LOGO_FETCH_TIMEOUT_MS = 5000

_SVG = js_re("svg", "i")

LogoResolutionKind = Literal["embedded", "refused", "failed"]


@dataclass(frozen=True, slots=True)
class LogoResolution:
  """What became of a stored logo URL. embedded: fetched, re-encoded, safe to hand to the template as a data URL;
  refused: the outbound URL guard said no (private address, non-http(s), redirect), the document renders without a
  logo; failed: transient or decode failure after the guard passed."""

  kind: LogoResolutionKind
  data_url: str | None = None


@dataclass
class _Inflight:
  done: anyio.Event
  result: LogoResolution = LogoResolution("failed")


# Concurrent renders of the same logo share one in-flight fetch and encode.
_logo_inflight: dict[str, _Inflight] = {}


def _trusted_logo_origins() -> list[str]:
  """The origin the deployment's own storage lives on. Logos uploaded through the app always resolve here, and on a
  self-hosted install it may legitimately be a private address, so it is exempt from the public-address check.
  Redirect refusal and the size cap still apply."""
  raw = settings.API_BASE_URL
  if not raw:
    return []
  origin = url_origin(raw)
  return [origin] if origin else []


def _is_trusted_logo_origin(logo_url: str) -> bool:
  origin = url_origin(logo_url)
  return origin is not None and origin in _trusted_logo_origins()


async def _resolve_logo_data_url(logo_url: str) -> LogoResolution:
  """Fetch a stored logo and re-encode it to a PNG data URL; concurrent calls for one URL share one request."""
  # Already embedded: nothing to fetch or convert.
  if logo_url.startswith("data:"):
    return LogoResolution("embedded", logo_url)

  cached = _logo_data_url_cache.get(logo_url)
  if cached and time.monotonic() - cached[1] < LOGO_CACHE_TTL_S:
    return LogoResolution("embedded", cached[0])

  inflight = _logo_inflight.get(logo_url)
  if inflight is not None:
    await inflight.done.wait()
    return inflight.result

  work = _Inflight(done=anyio.Event())
  _logo_inflight[logo_url] = work
  try:
    work.result = await _encode_logo(logo_url)
    return work.result
  finally:
    # Only successes are cached (in _encode_logo); dropping the in-flight entry lets a failure be retried.
    _logo_inflight.pop(logo_url, None)
    work.done.set()


# sharp's `density: 288`: the SVG's CSS pixels are taken at 72 dpi, so it rasterises at 4x its own size.
SVG_DENSITY_DPI = 288
# sharp's default limitInputPixels (0x3FFF squared): a larger raster throws, and the logo is dropped.
SHARP_LIMIT_INPUT_PIXELS = 0x3FFF * 0x3FFF
# The CSS size of an SVG with neither width/height nor a viewBox: the default object size of a replaced element.
_SVG_DEFAULT_SIZE = (300.0, 150.0)


def _svg_size(content: bytes) -> tuple[float, float]:
  """The SVG's own width and height in CSS px: its width/height attributes; a missing one follows the viewBox ratio,
  and with neither attribute the viewBox is the size."""
  from xml.etree import ElementTree

  from weasyprint.svg import SVG

  svg = SVG(ElementTree.fromstring(content), None, None)
  width, height = svg.get_intrinsic_size(16)
  viewbox = svg.get_viewbox()
  if viewbox and len(viewbox) == 4 and viewbox[2] > 0 and viewbox[3] > 0:
    if not width and not height:
      width, height = viewbox[2], viewbox[3]
    elif not height:
      height = width * viewbox[3] / viewbox[2]
    elif not width:
      width = height * viewbox[2] / viewbox[3]
  return float(width or _SVG_DEFAULT_SIZE[0]), float(height or _SVG_DEFAULT_SIZE[1])


def _rasterise_svg(content: bytes) -> "PILImage":
  """The SVG alone, on a transparent background, at SVG_DENSITY_DPI: a page the SVG's own size holding only the
  image, rendered with a transparent fill."""
  import pypdfium2
  from weasyprint import HTML
  from weasyprint.urls import URLFetcher

  width, height = _svg_size(content)
  scale = SVG_DENSITY_DPI / 72
  if width * scale * height * scale > SHARP_LIMIT_INPUT_PIXELS:
    raise ValueError("Input image exceeds pixel limit")
  data_url = "data:image/svg+xml;base64," + base64.b64encode(content).decode()
  style = f"@page{{margin:0;size:{width}px {height}px}}html,body{{margin:0}}img{{display:block;width:{width}px;height:{height}px}}"
  html = f'<html><head><style>{style}</style></head><body><img src="{data_url}"></body></html>'
  # Only data: URLs load. A tenant's SVG may name http(s) or file URLs (an image element, an @import in its style),
  # which WeasyPrint's default fetcher would request from this server; sharp/librsvg in Accounted fetched nothing.
  pdf = HTML(string=html, url_fetcher=URLFetcher(allowed_protocols={"data"})).write_pdf()
  doc = pypdfium2.PdfDocument(pdf)
  try:
    # A PDF point is 4/3 CSS px, and the SVG's px are taken at 72 dpi.
    return doc[0].render(scale=scale * 4 / 3, fill_color=(0, 0, 0, 0)).to_pil()
  finally:
    doc.close()


def _encode_png(content: bytes, is_svg: bool) -> bytes:
  from PIL import Image, UnidentifiedImageError

  if is_svg:
    # sharp detects the format from the bytes and is_svg only adds the density, so a raster body served as SVG (or
    # starting with "<") still decodes as the raster it is.
    try:
      image = Image.open(io.BytesIO(content))
    except UnidentifiedImageError:
      # SVGs are rasterised at a higher density, or they come out at their intrinsic (often tiny) size and blurry.
      image = _rasterise_svg(content)
  else:
    image = Image.open(io.BytesIO(content))
  image.load()
  if image.mode not in ("RGB", "RGBA", "LA", "L"):
    image = image.convert("RGBA")
  # sharp's resize fit 'inside' withoutEnlargement: shrink to fit 600x600, never enlarge.
  image.thumbnail((LOGO_MAX_PX, LOGO_MAX_PX))
  out = io.BytesIO()
  image.save(out, format="PNG")
  return out.getvalue()


async def _encode_logo(logo_url: str) -> LogoResolution:
  try:
    # The signal bounds the body read too: api.common.fetch races every read of the stream against it.
    res = await safe_fetch(
      logo_url,
      {"signal": AbortSignal.timeout(LOGO_FETCH_TIMEOUT_MS)},
      SafeFetchOptions(trusted_origins=tuple(_trusted_logo_origins())),
    )
  except Exception as err:  # any fetch failure: refused by the guard, else transient
    if is_unsafe_url_error(err):
      logo_log.warn(
        "logo URL refused by outbound URL guard; rendering without logo",
        {"reason": getattr(err, "reason", None), "detail": getattr(err, "detail", None)},
      )
      return LogoResolution("refused")
    return LogoResolution("failed")

  try:
    if not (200 <= res.status_code < 300):
      return LogoResolution("failed")
    # Declared Content-Length is checked before any byte is read, and the stream is cut off at the cap.
    content = await read_body_with_cap(res, LOGO_UPLOAD_MAX_BYTES)
    if not content:
      return LogoResolution("failed")
    content_type = res.headers.get("content-type") or ""
    is_svg = bool(_SVG.search(content_type)) or js_trim_start(content[:256].decode("utf-8", "replace")).startswith("<")
    png = await anyio.to_thread.run_sync(lambda: _encode_png(content, is_svg))
    data_url = f"data:image/png;base64,{base64.b64encode(png).decode()}"

    # Refresh insertion order so eviction is LRU-ish, then bound the cache.
    _logo_data_url_cache.pop(logo_url, None)
    if len(_logo_data_url_cache) >= LOGO_CACHE_MAX:
      _logo_data_url_cache.pop(next(iter(_logo_data_url_cache)), None)
    _logo_data_url_cache[logo_url] = (data_url, time.monotonic())
    return LogoResolution("embedded", data_url)
  except Exception:  # a decode or read failure degrades to "failed", never breaks the render
    return LogoResolution("failed")


async def embeddable_logo_url(logo_url: str | None) -> str | None:
  """The logo URL to hand a PDF template: an embedded PNG data URL when the stored logo could be fetched and
  re-encoded, None when there is none or the outbound URL guard refused it.

  On a transient failure the original URL is kept only when it points at our own storage origin (the "never worse
  than before" fallback). For any other origin the logo is dropped: handing the renderer a remote URL means it fetches
  it unguarded, which is exactly the request this module exists to prevent."""
  if not logo_url:
    return None
  resolution = await _resolve_logo_data_url(logo_url)
  if resolution.kind == "embedded":
    return resolution.data_url
  if resolution.kind == "refused":
    return None
  return logo_url if _is_trusted_logo_origin(logo_url) else None
