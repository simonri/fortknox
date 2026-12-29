"""The PDF a signing request covers (src/lib/signing/document.ts), on a real archive: Accounted tests it through requests.test.ts and
seal.test.ts, whose ports come with corporate.api.07 part 2."""

import io
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.documents_bucket import LocalDocumentsBucket
from api.signing import document as signing_document
from api.signing.document import SignableDocument, load_signable_document, pdf_page_count, sha256_hex
from api.tests.corporate.signing_world import one_page_pdf
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.reconciliation.conftest import bucket as bucket
from pyhanko.pdf_utils.reader import PdfFileReader
from pyhanko.pdf_utils.writer import copy_into_new_writer
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def encrypted(pdf: bytes, user_password: str) -> bytes:
  writer, out = copy_into_new_writer(PdfFileReader(io.BytesIO(pdf))), io.BytesIO()
  writer.encrypt(owner_pass="owner", user_pass=user_password)
  writer.write(out)
  return out.getvalue()


class Archive:
  def __init__(self, session: AsyncSession, seeded: Seeded, bucket: LocalDocumentsBucket) -> None:
    self.session, self.seeded, self.bucket = session, seeded, bucket

  async def add(self, data: bytes | None, **columns: Any) -> UUID:
    row = {
      "id": uuid4(),
      "company_id": self.seeded.company_id,
      "user_id": self.seeded.user_id,
      "file_name": "avtal.pdf",
      "mime_type": "application/pdf",
      "file_size_bytes": len(data or b""),
      "sha256_hash": sha256_hex(data or b""),
      **columns,
    }
    row["storage_path"] = f"documents/{self.seeded.company_id}/{row['id']}.pdf"
    await self.session.execute(text(f"INSERT INTO document_attachments ({', '.join(row)}) VALUES ({', '.join(f':{c}' for c in row)})"), row)
    if data is not None:
      await self.bucket.upload(row["storage_path"], data, content_type="application/pdf")
    document_id: UUID = row["id"]
    return document_id

  async def load(self, document_id: UUID, **options: Any) -> SignableDocument | str:
    return await load_signable_document(self.session, str(self.seeded.company_id), str(document_id), **options)


@pytest.fixture(scope="module")
def pdf() -> bytes:
  return one_page_pdf()


@pytest_asyncio.fixture
async def archive(session: AsyncSession, bucket: LocalDocumentsBucket) -> Archive:
  return Archive(session, await seed_company(session), bucket)


async def test_loads_a_pdf_whose_stored_bytes_still_hash_to_its_row(archive: Archive, pdf: bytes) -> None:
  document_id, seeded = await archive.add(pdf), archive.seeded
  expected = SignableDocument(str(document_id), str(seeded.company_id), str(seeded.user_id), "avtal.pdf", sha256_hex(pdf), pdf)
  assert await archive.load(document_id) == expected
  assert await archive.load(document_id, expected_sha256=sha256_hex(pdf)) == expected
  assert await archive.load(document_id, expected_sha256="0" * 64) == "SIGNING_DOCUMENT_CHANGED"


async def test_finds_only_the_companys_own_documents(archive: Archive, pdf: bytes, session: AsyncSession) -> None:
  other = await seed_company(session)
  assert await load_signable_document(session, str(other.company_id), str(await archive.add(pdf))) == "SIGNING_DOCUMENT_NOT_FOUND"
  assert await archive.load(uuid4()) == "SIGNING_DOCUMENT_NOT_FOUND"


async def test_refuses_bytes_that_changed_or_are_gone_which_a_preview_does_not_read(archive: Archive, pdf: bytes) -> None:
  changed = await archive.add(pdf, sha256_hash="ab" * 32)
  gone = await archive.add(None)
  assert (await archive.load(changed), await archive.load(gone)) == ("SIGNING_DOCUMENT_CHANGED", "SIGNING_DOCUMENT_NOT_FOUND")
  for document_id in (changed, gone):
    preview = await archive.load(document_id, check_bytes=False)
    assert isinstance(preview, SignableDocument)
    assert preview.bytes == b""


async def test_refuses_what_is_not_a_pdf_an_old_version_and_a_file_over_the_limit(archive: Archive, pdf: bytes, monkeypatch: pytest.MonkeyPatch) -> None:
  image, old = await archive.add(pdf, mime_type="image/png"), await archive.add(pdf, is_current_version=False)
  assert (await archive.load(image), await archive.load(old)) == ("SIGNING_DOCUMENT_UNSUPPORTED", "SIGNING_DOCUMENT_UNSUPPORTED")
  assert isinstance(await archive.load(old, require_current_version=False), SignableDocument)
  exact, understated = await archive.add(pdf), await archive.add(pdf, file_size_bytes=1)
  monkeypatch.setattr(signing_document, "SIGNING_MAX_DOCUMENT_BYTES", len(pdf))
  assert isinstance(await archive.load(exact), SignableDocument)
  monkeypatch.setattr(signing_document, "SIGNING_MAX_DOCUMENT_BYTES", len(pdf) - 1)
  assert await archive.load(exact, check_bytes=False) == "SIGNING_DOCUMENT_UNSUPPORTED"
  assert await archive.load(understated) == "SIGNING_DOCUMENT_UNSUPPORTED"


async def test_refuses_an_encrypted_or_unreadable_pdf(archive: Archive, pdf: bytes) -> None:
  # The second opens without a password but is encrypted all the same: the signed copy cannot be built from it.
  for data in (encrypted(pdf, "secret"), encrypted(pdf, ""), b"%PDF-1.7 not really"):
    assert await archive.load(await archive.add(data)) == "SIGNING_DOCUMENT_UNSUPPORTED"
    assert await pdf_page_count(data) is None
  assert await pdf_page_count(pdf) == 1
