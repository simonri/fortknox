"""Photos made fit for the model (port of src/lib/documents/read/image.ts; the size, the HEIC types and the HEIC
decoder were ported early by documents.api.01 for the viewer's preview).

The model refuses an image above 5 MB as sent, and a 12 MP phone photo is routinely 3 to 5 MB, so a receipt
photographed on a phone came back "image exceeds 5 MB maximum" (seen 2026-09-22, two 4.2 MB Skatteverket photos). The
inbox extension solved the same thing for underlag: rotate by EXIF, fit inside 2000 px, JPEG 80. Same numbers here so
a photo reads the same whichever door it came through. HEIC/HEIF (the iPhone default) is decoded first.

sharp becomes Pillow (npm_deps.csv), as for the preview: the bytes differ from sharp's mozjpeg; the picture, its size
and the quality setting are the same.
"""

import io
from dataclasses import dataclass

import anyio
import pillow_heif
from PIL import Image, ImageOps

from api.ai.types import AiImageMediaType
from api.common.logger import create_logger
from api.money import js_math_round

log = create_logger("documents/read/image")

# The 5 MB limit is on the base64 the API receives, which is 4/3 of the file: a 4.13 MB photo was refused as
# "5506368 bytes > 5242880". 3.5 MB leaves room.
IMAGE_DOWNSCALE_THRESHOLD_BYTES = int(3.5 * 1024 * 1024)
# The model also refuses an image with a side over 8000 px, however small the file ("At least one of the image
# dimensions exceed max allowed size: 8000 pixels"). A long receipt strip or a full-page screenshot passes the byte
# threshold, so it was sent as it was and the reading was lost. Such an image gets the same fit as a large file. The
# model shrinks every image to its own long-edge limit before reading it, so a strip that long loses detail whatever is
# sent: it is shrunk, not split.
IMAGE_DOWNSCALE_THRESHOLD_PX = 8000
IMAGE_MAX_DIMENSION = 2000

HEIC_MIME_TYPES: tuple[str, ...] = ("image/heic", "image/heif")

# heic-convert's `quality: 0.9` (its JPEG encoder takes 0-1).
_HEIC_JPEG_QUALITY = 90
# sharp's `.jpeg({ quality: 80 })` for the model.
_MODEL_JPEG_QUALITY = 80


def _decode_heic(data: bytes) -> bytes:
  heif = pillow_heif.open_heif(data, convert_hdr_to_8bit=True)
  image = Image.frombytes(heif.mode, heif.size, heif.data, "raw", heif.mode, heif.stride)
  out = io.BytesIO()
  image.convert("RGB").save(out, format="JPEG", quality=_HEIC_JPEG_QUALITY)
  return out.getvalue()


async def decode_heic_to_jpeg(data: bytes) -> bytes:
  """HEIC/HEIF (the iPhone default) decoded to JPEG with libheif (pillow-heif, which replaces heic-convert). Raises on
  a file the decoder rejects."""
  return await anyio.to_thread.run_sync(_decode_heic, data)


@dataclass(frozen=True, slots=True)
class FittedImage:
  data: bytes
  media_type: AiImageMediaType


def _fit_inside(width: int, height: int, box: int) -> tuple[int, int]:
  """sharp's `fit: 'inside'` with `withoutEnlargement`: the long edge to the box, the other edge rounded half up."""
  if width <= box and height <= box:
    return width, height
  if width >= height:
    return box, max(1, int(js_math_round(height * box / width)))
  return max(1, int(js_math_round(width * box / height))), box


class _EndOfDataRefused(io.BytesIO):
  """The bytes, refusing a read past their end once decoding starts. WeasyPrint sets Pillow's process-wide
  LOAD_TRUNCATED_IMAGES on import, which pads a cut-off file with gray; sharp refuses it, and so does the fit."""

  decoding = False

  def read(self, size: int | None = -1) -> bytes:
    chunk = super().read(size)
    if self.decoding and size and not chunk:
      raise OSError("image file is truncated")
    return chunk


def _fit(data: bytes) -> bytes:
  source = _EndOfDataRefused(data)
  with Image.open(source) as opened:
    source.decoding = True
    upright = ImageOps.exif_transpose(opened)
    size = _fit_inside(upright.width, upright.height, IMAGE_MAX_DIMENSION)
    fitted = upright.resize(size, Image.Resampling.LANCZOS) if size != upright.size else upright
    if fitted.mode in ("RGBA", "LA", "PA") or (fitted.mode == "P" and "transparency" in fitted.info):
      # JPEG has no alpha: a transparent background turned black, and dark text on it vanished.
      rgba = fitted.convert("RGBA")
      flat = Image.new("RGB", rgba.size, (255, 255, 255))
      flat.paste(rgba, mask=rgba.getchannel("A"))
      fitted = flat
    out = io.BytesIO()
    fitted.convert("RGB").save(out, format="JPEG", quality=_MODEL_JPEG_QUALITY)
    return out.getvalue()


def _side_over_model_limit(data: bytes) -> bool:
  try:
    with Image.open(io.BytesIO(data)) as opened:
      return max(opened.size) > IMAGE_DOWNSCALE_THRESHOLD_PX
  except Image.DecompressionBombError:
    # Over Pillow's pixel-count ceiling (sharp's limitInputPixels, off in the TS): no image that big fits in 8000 x 8000.
    return True
  except Exception:
    return False


async def _has_side_over_model_limit(data: bytes) -> bool:
  """Whether a side of the image is over the model's limit. Read from the header, so nothing is decoded. A header the
  image library cannot read counts as no, and the image goes out as it was, as before (a refusal by the model is
  stamped on the document as its read error)."""
  return await anyio.to_thread.run_sync(_side_over_model_limit, data)


async def fit_image_for_model(data: bytes, mime_type: str) -> FittedImage | None:
  """The photo as the model may take it: as it is when small and not a HEIC, otherwise turned upright by EXIF, fitted
  inside 2000 px and re-encoded as JPEG 80. A small image with a side over the model's 8000 px limit gets the same
  fit. None for a HEIC nothing could decode (it has no readable form) and for an image with a side over the limit that
  cannot be fitted (the model refuses it as it is); any other oversized image that cannot be decoded is still sent as it
  is, worth the attempt."""
  is_heic = mime_type in HEIC_MIME_TYPES
  small = len(data) <= IMAGE_DOWNSCALE_THRESHOLD_BYTES
  side_over_limit = not is_heic and small and await _has_side_over_model_limit(data)
  if not is_heic and small and not side_over_limit:
    return FittedImage(data=data, media_type=mime_type)  # type: ignore[arg-type]
  try:
    try:
      converted = await anyio.to_thread.run_sync(_fit, data)
    except Exception:
      # Pillow reads a HEIC only through the HEIC decoder (as sharp's prebuilt libvips had none).
      if not is_heic:
        raise
      converted = await anyio.to_thread.run_sync(_fit, await decode_heic_to_jpeg(data))
    return FittedImage(data=converted, media_type="image/jpeg")
  except Exception as err:
    log.warn("image not fitted for the model", {"mime": mime_type, "bytes": len(data), "reason": str(err)})
    # A HEIC nothing could decode has no readable form. An image with a side over the model's limit is refused as it
    # is, so it is not sent either; any other oversized file is still worth the attempt.
    if is_heic or side_over_limit or await _has_side_over_model_limit(data):
      return None
    return FittedImage(data=data, media_type=mime_type)  # type: ignore[arg-type]
