"""Bank files as arrivals (port of src/lib/import/bank-file/__tests__/arrival.test.ts). The arrivals land in the database;
only the documents bucket is faked."""

import hashlib
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import service as bookkeeping
from api.bookkeeping.document_service import StoredObject
from api.documents.arrivals import ArrivalOriginalRef
from api.sie.bank_file.arrival import archive_bank_file_original, bank_file_original_path, record_bank_file_arrival
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

DATA = b"Datum;Text;Belopp\n2026-10-01;Hyra;-100,00\n"
FILE_HASH = "f" * 64
FILENAME = "kontoutdrag oktober.csv"
IMPORT_ID = "33333333-3333-4333-8333-333333333333"
FETCHED_BY = {"type": "user", "user_id": "22222222-2222-4222-8222-222222222222"}


class Bucket:
  """The documents bucket: refuses to overwrite, and fails every call while `down`."""

  def __init__(self) -> None:
    self.stored: dict[str, tuple[bytes, str]] = {}
    self.downloads: list[str] = []
    self.upserts: list[bool] = []
    self.refuses = False
    self.down = False

  async def upload(self, path: str, data: bytes, content_type: str, *, upsert: bool) -> str | None:
    self.upserts.append(upsert)
    if self.down:
      raise OSError("network")
    if self.refuses:
      return "denied"
    if path in self.stored:
      return "The resource already exists"
    self.stored[path] = (data, content_type)
    return None

  async def download(self, path: str) -> StoredObject:
    self.downloads.append(path)
    if self.down:
      raise OSError("network")
    if path not in self.stored:
      return StoredObject(None, "Object not found")
    return StoredObject(self.stored[path][0], None, path, self.stored[path][1])


@pytest.fixture
def bucket(monkeypatch: pytest.MonkeyPatch) -> Bucket:
  fake = Bucket()
  monkeypatch.setattr(bookkeeping, "upload_documents_bucket_object", fake.upload)
  monkeypatch.setattr(bookkeeping, "download_documents_bucket_object", fake.download)
  return fake


def _path(company: UUID) -> str:
  return f"documents/{company}/arrivals/bank_file/{FILE_HASH}/kontoutdrag_oktober.csv"


def _sha(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


class TestBankFileOriginalPath:
  def test_keys_the_original_by_company_and_content_hash_with_the_file_name_as_one_plain_segment(self) -> None:
    company = uuid4()
    assert bank_file_original_path(company, FILE_HASH, FILENAME) == _path(company)
    assert bank_file_original_path(company, FILE_HASH, "../../etc/passwd") == f"documents/{company}/arrivals/bank_file/{FILE_HASH}/passwd"

  def test_names_nothing_for_a_hash_or_company_id_that_cannot_be_a_key(self) -> None:
    assert bank_file_original_path(uuid4(), "../other", "a.csv") is None
    assert bank_file_original_path("company-1", FILE_HASH, "a.csv") is None


@pytest.mark.asyncio
class TestArchiveBankFileOriginal:
  async def test_stores_the_file_as_it_came_without_overwriting_and_describes_it(self, bucket: Bucket) -> None:
    company = uuid4()
    ref = await archive_bank_file_original(company, file_hash=FILE_HASH, filename=FILENAME, data=DATA, mime="text/csv")
    assert bucket.stored == {_path(company): (DATA, "text/csv")}
    assert bucket.upserts == [False]
    assert ref == {"path": _path(company), "sha256": _sha(DATA), "size": len(DATA), "mime": "text/csv"}

  async def test_reuses_the_object_an_earlier_preview_stored_describing_the_bytes_there(self, bucket: Bucket) -> None:
    company = uuid4()
    bucket.stored[_path(company)] = (b"earlier copy", "text/csv")
    ref = await archive_bank_file_original(company, file_hash=FILE_HASH, filename=FILENAME, data=DATA, mime="")
    assert bucket.downloads == [_path(company)]
    assert ref == {"path": _path(company), "sha256": _sha(b"earlier copy"), "size": 12, "mime": "text/csv"}

  async def test_returns_none_instead_of_raising_when_storage_refuses_or_raises(self, bucket: Bucket) -> None:
    bucket.refuses = True
    assert await archive_bank_file_original(uuid4(), file_hash=FILE_HASH, filename="a.csv", data=DATA) is None
    assert len(bucket.downloads) == 1
    bucket.down = True
    assert await archive_bank_file_original(uuid4(), file_hash=FILE_HASH, filename="a.csv", data=DATA) is None
    assert len(bucket.upserts) == 2
    assert await archive_bank_file_original(uuid4(), file_hash="not-a-hash", filename="a.csv", data=DATA) is None
    assert len(bucket.upserts) == 2


async def _record(session: AsyncSession, company: UUID, via: Any = "app", original: ArrivalOriginalRef | None = None) -> None:
  await record_bank_file_arrival(
    session,
    company,
    import_id=IMPORT_ID,
    file_hash=FILE_HASH,
    filename=FILENAME,
    file_format="seb",
    transaction_count=2,
    imported_count=2,
    date_from="2026-10-01",
    date_to="2026-10-31",
    fetched_by=FETCHED_BY,
    via=via,
    original=original,
  )


async def _arrivals(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  return [dict(row) for row in (await session.execute(text("SELECT * FROM arrivals WHERE company_id = :c"), {"c": company})).mappings()]


@pytest.mark.asyncio
class TestRecordBankFileArrival:
  async def test_records_the_import_pointing_at_the_original_parse_archived(self, session: AsyncSession, company: UUID, bucket: Bucket) -> None:
    bucket.stored[_path(company)] = (DATA, "text/csv")
    await _record(session, company)

    assert bucket.downloads == [_path(company)]
    [arrival] = await _arrivals(session, company)
    assert {key: arrival[key] for key in ("source", "source_ref", "fetched_by", "original_path", "original_sha256", "original_mime", "original_size")} == {
      "source": "bank_file",
      "source_ref": IMPORT_ID,
      "fetched_by": FETCHED_BY,
      "original_path": _path(company),
      "original_sha256": _sha(DATA),
      "original_mime": "text/csv",
      "original_size": len(DATA),
    }
    assert arrival["source_meta"] == {
      "via": "app",
      "bank_file_import_id": IMPORT_ID,
      "filename": FILENAME,
      "file_hash": FILE_HASH,
      "format": "seb",
      "transaction_count": 2,
      "imported_count": 2,
      "date_from": "2026-10-01",
      "date_to": "2026-10-31",
    }
    outputs = await session.scalar(text("SELECT count(*) FROM arrival_outputs WHERE arrival_id = :a"), {"a": arrival["id"]})
    assert outputs == 0

  async def test_uses_an_original_the_caller_just_archived_without_reading_it_back(self, session: AsyncSession, company: UUID, bucket: Bucket) -> None:
    await _record(session, company, "partner_api", {"path": _path(company), "sha256": "a" * 64, "size": 10, "mime": "text/csv"})
    assert bucket.downloads == []
    [arrival] = await _arrivals(session, company)
    assert (arrival["original_path"], arrival["original_sha256"], arrival["original_size"]) == (_path(company), "a" * 64, 10)

  async def test_still_records_the_arrival_when_no_original_was_kept_and_says_so(self, session: AsyncSession, company: UUID, bucket: Bucket) -> None:
    await _record(session, company)
    [arrival] = await _arrivals(session, company)
    assert (arrival["original_path"], arrival["original_sha256"]) == (None, None)
    assert arrival["source_meta"]["original_missing"] == "not_archived"

  async def test_never_raises(self, session: AsyncSession, company: UUID, bucket: Bucket) -> None:
    bucket.down = True
    await _record(session, company)
    # A company that does not exist: the insert fails, and the session is still usable.
    stranger = uuid4()
    await _record(session, stranger, original={"path": _path(stranger)})
    assert await _arrivals(session, company) == await _arrivals(session, stranger) == []
