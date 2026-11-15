"""Receipt images for upload and archive tests: the port of Accounted's tests/fixtures/receipt-images.ts.

Complete 8x8 images generated with sharp from RGB (73, 115, 191). embedded-pdf.jpeg adds a valid JPEG COM segment
containing %PDF-. receipt.heic is receipt.jpeg at 64x64, re-encoded by macOS sips (HEVC in HEIF). These are
decodable files, not just magic-byte stubs or customer records. The bytes are Accounted's, copied unchanged into
receipt_images/.
"""

from pathlib import Path
from typing import Literal

RECEIPT_IMAGE_FORMATS: tuple[Literal["jpeg"], Literal["png"], Literal["webp"]] = ("jpeg", "png", "webp")
type ReceiptImageFormat = Literal["jpeg", "png", "webp"]

_DIR = Path(__file__).parent / "receipt_images"


# 'heic' is not in RECEIPT_IMAGE_FORMATS: the declared-versus-detected matrices are about formats the archive re-encodes.
def receipt_image(fmt: ReceiptImageFormat | Literal["embedded-pdf", "heic"]) -> bytes:
  name = "embedded-pdf.jpeg" if fmt == "embedded-pdf" else f"receipt.{fmt}"
  return (_DIR / name).read_bytes()
