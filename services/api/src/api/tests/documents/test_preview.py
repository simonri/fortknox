"""Port of src/lib/documents/__tests__/preview.test.ts (7 cases). The photos are made with Pillow (the TS made them
with sharp); the HEIC decoder is faked where the TS mocked it. The storage double is the TS's makeStorage."""

import io
from dataclasses import dataclass, field
from typing import Any

import pillow_heif
import pytest
from api.bookkeeping.service import StoredObject
from api.documents.preview import PREVIEW_MIN_BYTES, DocumentsBucket, ensure_preview, make_preview, needs_preview, preview_path
from api.documents.read import image as read_image
from PIL import Image

pytestmark = pytest.mark.asyncio


def photo(width: int, height: int) -> bytes:
  out = io.BytesIO()
  Image.new("RGB", (width, height), (200, 180, 160)).save(out, format="JPEG", quality=95)
  return out.getvalue()


def metadata(data: bytes) -> tuple[str | None, int, int]:
  with Image.open(io.BytesIO(data)) as opened:
    return opened.format, opened.width, opened.height


@dataclass
class Storage:
  """makeStorage(files): a documents bucket over a dict, recording downloads and uploads."""

  files: dict[str, bytes]
  downloads: list[str] = field(default_factory=list)
  uploads: list[dict[str, Any]] = field(default_factory=list)

  async def download(self, path: str) -> StoredObject:
    self.downloads.append(path)
    data = self.files.get(path)
    return StoredObject(data=data) if data else StoredObject(data=None, error="Object not found")

  async def upload(self, path: str, data: bytes, content_type: str) -> str | None:
    self.uploads.append({"path": path, "bytes": data, "content_type": content_type})
    return None

  @property
  def bucket(self) -> DocumentsBucket:
    return DocumentsBucket(download=self.download, upload=self.upload)


DOC = {"id": "doc-1", "company_id": "co-1", "mime": "image/jpeg", "storage_path": "documents/co-1/u/doc-1.jpg"}


@pytest.fixture
def decode_heic(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
  calls: list[bytes] = []
  wide = photo(3000, 1000)

  async def fake(data: bytes) -> bytes:
    calls.append(data)
    return wide

  monkeypatch.setattr(read_image, "decode_heic_to_jpeg", fake)
  return calls


class TestNeedsPreview:
  async def test_previews_every_heic_and_a_photo_large_enough_to_shrink_pdfs_small_photos_and_rows_without_a_size_go_as_they_are(self) -> None:
    assert needs_preview("image/heic", None) is True
    assert needs_preview("image/heif", 10) is True
    assert needs_preview("image/jpeg", PREVIEW_MIN_BYTES + 1) is True
    assert needs_preview("image/png", 5_000_000) is True
    assert needs_preview("image/jpeg", 80_000) is False
    assert needs_preview("image/jpeg", None) is False
    assert needs_preview("application/pdf", 9_000_000) is False

  async def test_keeps_previews_outside_the_documents_prefix_members_can_read(self) -> None:
    assert preview_path("co-1", "doc-1") == "previews/co-1/doc-1-v1.jpg"


class TestMakePreview:
  async def test_shrinks_a_large_photo_to_at_most_2000_px_on_the_long_edge_as_jpeg(self) -> None:
    fmt, width, height = metadata(await make_preview(photo(4000, 3000), "image/jpeg"))
    assert fmt == "JPEG"
    assert max(width, height) == 2000

  async def test_decodes_a_heic_first_since_sharp_cannot(self, decode_heic: list[bytes]) -> None:
    out = await make_preview(b"HEIC", "image/heic")
    assert decode_heic == [b"HEIC"]
    assert metadata(out)[1] == 2000


class TestEnsurePreview:
  async def test_returns_the_kept_preview_without_touching_the_original(self) -> None:
    storage = Storage({"previews/co-1/doc-1-v1.jpg": b"KEPT"})
    assert await ensure_preview(storage.bucket, DOC) == b"KEPT"
    assert len(storage.downloads) == 1
    assert storage.uploads == []

  async def test_makes_it_once_from_the_original_and_keeps_it_under_previews(self) -> None:
    storage = Storage({DOC["storage_path"]: photo(3000, 2000)})
    out = await ensure_preview(storage.bucket, DOC)
    assert out is not None
    assert len(storage.uploads) == 1
    assert (storage.uploads[0]["path"], storage.uploads[0]["content_type"]) == ("previews/co-1/doc-1-v1.jpg", "image/jpeg")

  async def test_never_throws_no_original_or_no_storage_at_all_gives_none_so_the_caller_serves_the_file(self) -> None:
    assert await ensure_preview(Storage({}).bucket, DOC) is None
    assert await ensure_preview(None, DOC) is None

  async def test_reads_no_original_whose_key_is_not_inside_the_document_company_and_keeps_nothing(self) -> None:
    elsewhere = {**DOC, "storage_path": "documents/co-2/u/doc-9.jpg"}
    storage = Storage({elsewhere["storage_path"]: photo(3000, 2000)})
    assert await ensure_preview(storage.bucket, elsewhere) is None
    # Only the company's own previews/ key was looked at.
    assert storage.downloads == ["previews/co-1/doc-1-v1.jpg"]
    assert storage.uploads == []


class TestPortExtras:
  """Python-only checks of what the TS took from sharp and heic-convert as given."""

  async def test_decodes_a_real_heic_and_turns_a_sideways_photo_upright(self) -> None:
    out = io.BytesIO()
    pillow_heif.from_pillow(Image.new("RGB", (64, 32), (10, 120, 200))).save(out, quality=80)
    fmt, width, height = metadata(await read_image.decode_heic_to_jpeg(out.getvalue()))
    assert (fmt, width, height) == ("JPEG", 64, 32)

    sideways = io.BytesIO()
    exif = Image.Exif()
    exif[0x0112] = 6  # Orientation: rotate 90 CW to view
    Image.new("RGB", (3000, 1500), (1, 2, 3)).save(sideways, format="JPEG", exif=exif)
    assert metadata(await make_preview(sideways.getvalue(), "image/jpeg"))[1:] == (1000, 2000)

  async def test_never_enlarges_a_small_photo_and_flattens_alpha(self) -> None:
    small = io.BytesIO()
    Image.new("RGBA", (300, 200), (255, 0, 0, 0)).save(small, format="PNG")
    out = await make_preview(small.getvalue(), "image/png")
    assert metadata(out) == ("JPEG", 300, 200)

  async def test_a_storage_layer_that_raises_still_gives_none(self) -> None:
    async def broken(path: str) -> StoredObject:
      raise RuntimeError("storage down")

    async def upload(path: str, data: bytes, content_type: str) -> str | None:
      return None

    assert await ensure_preview(DocumentsBucket(download=broken, upload=upload), DOC) is None
