"""Photos made fit for the model (port of src/lib/documents/read/image.ts; the size, the HEIC types and the HEIC
decoder were ported early by documents.api.01 for the viewer's preview).

The model refuses an image above 5 MB as sent, and a 12 MP phone photo is routinely 3 to 5 MB, so a receipt
photographed on a phone came back "image exceeds 5 MB maximum" (prod 2026-09-22, two 4.2 MB Skatteverket photos). The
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


def _fit(data: bytes) -> bytes:
  with Image.open(io.BytesIO(data)) as opened:
    upright = ImageOps.exif_transpose(opened)
    size = _fit_inside(upright.width, upright.height, IMAGE_MAX_DIMENSION)
    fitted = upright.resize(size, Image.Resampling.LANCZOS) if size != upright.size else upright
    if fitted.mode in ("RGBA", "LA", "PA") or (fitted.mode == "P" and "transparency" in fitted.info):
      # A JPEG has no alpha: sharp flattens onto black, its default background.
      rgba = fitted.convert("RGBA")
      flat = Image.new("RGB", rgba.size, (0, 0, 0))
      flat.paste(rgba, mask=rgba.getchannel("A"))
      fitted = flat
    out = io.BytesIO()
    fitted.convert("RGB").save(out, format="JPEG", quality=_MODEL_JPEG_QUALITY)
    return out.getvalue()


async def fit_image_for_model(data: bytes, mime_type: str) -> FittedImage | None:
  """The photo as the model may take it: as it is when small and not a HEIC, otherwise turned upright by EXIF, fitted
  inside 2000 px and re-encoded as JPEG 80. None for a HEIC nothing could decode (it has no readable form); an
  oversized image that cannot be decoded is still sent as it is, worth the attempt."""
  is_heic = mime_type in HEIC_MIME_TYPES
  if not is_heic and len(data) <= IMAGE_DOWNSCALE_THRESHOLD_BYTES:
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
    # A HEIC nothing could decode has no readable form; an oversized JPEG is still worth the attempt.
    return None if is_heic else FittedImage(data=data, media_type=mime_type)  # type: ignore[arg-type]
