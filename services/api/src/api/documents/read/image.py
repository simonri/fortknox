"""The image pieces of src/lib/documents/read/image.ts the inline viewer and its previews need, ported early by
documents.api.01: the size the model (and the viewer's preview) gets, the HEIC types and the HEIC decoder. The rest of
the file (fitImageForModel) stays documents.api.03's.

The model refuses an image above 5 MB as sent, and a 12 MP phone photo is routinely 3 to 5 MB. The inbox extension
solved the same thing for underlag: rotate by EXIF, fit inside 2000 px. Same numbers here so a photo reads the same
whichever door it came through.
"""

import io

import anyio
import pillow_heif
from PIL import Image

IMAGE_MAX_DIMENSION = 2000

HEIC_MIME_TYPES: tuple[str, ...] = ("image/heic", "image/heif")

# heic-convert's `quality: 0.9` (its JPEG encoder takes 0-1).
_HEIC_JPEG_QUALITY = 90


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
