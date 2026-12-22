"""Port of src/lib/core/documents/__tests__/document-service.test.ts, the cases that touch the database and the bucket,
against api.bookkeeping.document_service (the pure cases are test_document_content.py).

The TS mocked the Supabase client: a queue of query results and storage.from(...) stubs. Here the rows are real
(document_attachments, journal entries, the pins) and the bucket is a FakeBucket recording every call. Where the TS
queued a database error the database cannot produce on demand (a dropped connection), the insert is wrapped to fail
once. Accounted split storage calls between the caller's client and the service role (only the latter could remove
from the WORM bucket); Fortknox has one bucket client, so "removed via the service role, never the caller's client"
becomes "removed". The concurrent cases run their two requests one after the other, with the loser's earlier reads
replayed, because one test session cannot run two transactions at once.
"""

import json
import os
import re
import struct
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import document_service as svc
from api.bookkeeping import jobs as bookkeeping_jobs
from api.bookkeeping.document_content import MAX_DOCUMENT_SIZE as MAX_SIZE
from api.bookkeeping.document_content import (
  PENDING_DOCUMENT_UPLOAD_RETENTION_MS,
  SIGNED_DOCUMENT_UPLOAD_TTL_MS,
  build_pending_document_storage_path,
  build_reserved_document_storage_path,
  compute_sha256,
  detect_file_magic,
  is_archived_for_own_journal_entry,
  validate_document_file,
  validate_document_magic_bytes,
)
from api.bookkeeping.documents_bucket import DUPLICATE_MESSAGE, ListedObject, LocalDocumentsBucket, StoredBlob
from api.common.db_error import DatabaseError
from api.common.error_messages import get_error_message
from api.common.errors import classify_error, get_error_entry, is_period_lock_refusal
from api.common.file_storage import LocalFileStorage
from api.documents import repository as documents_repository
from api.documents import service as documents
from api.events.bus import event_bus
from api.tests.bookkeeping.documents_fakes import FakeBucket, PinReads, bucket_fixture, documents_owner_fixture  # noqa: F401 (fixtures)
from api.tests.fixtures.pg import Seeded, insert_document, insert_draft_journal_entry, insert_posted_journal_entry, scalar, seed_company
from api.tests.fixtures.receipt_images import RECEIPT_IMAGE_FORMATS, receipt_image
from api.worker._encoder import JSONEncoder
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

UPLOAD_ID = "33333333-3333-4333-8333-333333333333"


def pdf_buffer(payload: str = "test") -> bytes:
  return f"%PDF-1.4\n{payload}\n%%EOF\n".encode()


def iso_bmff(brand: str) -> bytes:
  data = bytearray(16)
  data[3] = 16
  data[4:8] = b"ftyp"
  data[8:12] = brand.encode()
  return bytes(data)


@pytest.fixture(autouse=True)
def cleared_event_bus(monkeypatch: pytest.MonkeyPatch) -> None:
  """The TS beforeEach ran eventBus.clear(): no app subscriber (documents' extraction handler stamps the row on
  document.uploaded) runs in these cases, only the ones a case adds. The registered handlers come back afterwards."""
  monkeypatch.setattr(event_bus, "_handlers", {})
  monkeypatch.setattr(event_bus, "_async", {})
  monkeypatch.setattr(event_bus, "_by_key", {})


@pytest_asyncio.fixture
async def tenant(session: AsyncSession) -> Seeded:
  return await seed_company(session)


@pytest.fixture
def uploaded() -> Any:
  """document.uploaded payloads seen by an in-transaction subscriber."""
  seen: list[Any] = []

  def handler(payload: Any, _session: Any) -> None:
    seen.append(payload)

  unsubscribe = event_bus.on("document.uploaded", handler)
  yield seen
  unsubscribe()


async def row(session: AsyncSession, document_id: str) -> dict[str, Any] | None:
  found = (await session.execute(text("SELECT * FROM document_attachments WHERE id = CAST(:id AS uuid)"), {"id": document_id})).mappings().first()
  return dict(found) if found else None


async def count_rows(session: AsyncSession, company_id: UUID) -> int:
  return await scalar(session, "SELECT count(*) FROM document_attachments WHERE company_id = :c", c=company_id)


def ids(t: Seeded) -> tuple[str, str]:
  return str(t.company_id), str(t.user_id)


@pytest.fixture
def worker_session(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> AsyncSession:
  """The bookkeeping worker jobs open their session on the test session: the rows they read live in its transaction."""

  class SessionContext:
    async def __aenter__(self) -> AsyncSession:
      return session

    async def __aexit__(self, *args: Any) -> None:
      return None

  async def commit() -> None:
    return None

  monkeypatch.setattr(bookkeeping_jobs, "AsyncSessionMaker", SessionContext)
  monkeypatch.setattr(session, "commit", commit)
  return session


def enqueued(manager: Any, actor: str) -> list[tuple[Any, ...]]:
  """The args of `actor`'s jobs on the request's JobQueueManager, through the worker's encoder as the flush sends them."""
  encoder = JSONEncoder()
  return [tuple(encoder.decode(encoder.encode({"a": list(args)}))["a"]) for name, args, _kwargs, _delay in manager._enqueued_jobs if name == actor]


def deferred_emits(manager: Any) -> list[dict[str, Any]]:
  return [args[0] for args in enqueued(manager, svc.EMIT_UPLOADED_ACTOR)]


def fail_insert_once(monkeypatch: pytest.MonkeyPatch, code: str, message: str) -> list[int]:
  """The next document insert answers a database error (a dropped connection the database cannot be made to drop)."""
  original = svc._insert_document
  calls: list[int] = []

  async def insert(session: AsyncSession, values: dict[str, Any]) -> Any:
    calls.append(1)
    if len(calls) == 1:
      return None, _FakeDbError(code, message)
    return await original(session, values)

  monkeypatch.setattr(svc, "_insert_document", insert)
  return calls


class _DriverError(Exception):
  def __init__(self, code: str, message: str) -> None:
    super().__init__(message)
    self.sqlstate = code
    self.message = message


class _FakeDbError(Exception):
  """A wrapped driver error carrying a SQLSTATE and message, read by pg_error_code / pg_error_message / db_error."""

  def __init__(self, code: str, message: str) -> None:
    super().__init__(message)
    self.orig = _DriverError(code, message)


# ── receipt image upload metadata ───────────────────────────────────────────────────────────────────────────────────

PAIRS = [(actual, declared) for actual in RECEIPT_IMAGE_FORMATS for declared in RECEIPT_IMAGE_FORMATS]


def _image_geometry(data: bytes) -> tuple[int, int, int]:
  """(width, height, channels) read from the container headers: PNG IHDR, JPEG SOF0, WebP VP8."""
  if data[:4] == b"\x89PNG":
    width, height, _depth, color = struct.unpack(">IIBB", data[16:26])
    return width, height, {2: 3, 6: 4, 0: 1}[color]
  if data[:2] == b"\xff\xd8":
    i = 2
    while i < len(data):
      marker, length = data[i + 1], struct.unpack(">H", data[i + 2 : i + 4])[0]
      if marker in (0xC0, 0xC1, 0xC2):
        height, width = struct.unpack(">HH", data[i + 5 : i + 9])
        return width, height, data[i + 9]
      i += 2 + length
  if data[8:12] == b"WEBP" and data[12:16] == b"VP8 ":
    width, height = struct.unpack("<HH", data[26:30])
    return width & 0x3FFF, height & 0x3FFF, 3
  raise AssertionError("not a decodable image header")


class TestReceiptImageUploadMetadata:
  @pytest.mark.parametrize("fmt", [*RECEIPT_IMAGE_FORMATS, "embedded-pdf"])
  async def test_uses_a_decodable_fixture(self, fmt: Any) -> None:
    # sharp decoded the fixture in the TS; the 8x8 RGB geometry is read from the container headers here.
    assert _image_geometry(receipt_image(fmt)) == (8, 8, 3)

  async def test_identifies_an_image_before_a_pdf_marker_embedded_inside_it(self) -> None:
    data = receipt_image("embedded-pdf")
    assert detect_file_magic(data) == "image/jpeg"
    assert validate_document_magic_bytes(data, "image/jpeg") is None
    assert re.search("matchar inte", validate_document_magic_bytes(data, "application/pdf") or "")

  @pytest.mark.parametrize(("actual", "declared"), PAIRS)
  async def test_archives_with_unchanged_bytes_and_detected_metadata(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, actual: Any, declared: str
  ) -> None:
    data = receipt_image(actual)
    company, user = ids(tenant)
    doc = await svc.upload_document(session, user, company, {"name": f"receipt.{declared}", "buffer": data, "type": f"image/{declared}"})
    path, stored, content_type, upsert = bucket.calls["upload"][0]
    assert (stored, content_type, upsert) == (data, f"image/{actual}", False)
    assert path == doc["storage_path"]
    saved = await row(session, doc["id"])
    assert saved is not None
    assert (saved["file_name"], saved["mime_type"], saved["sha256_hash"], saved["file_size_bytes"]) == (
      f"receipt.{declared}",
      f"image/{actual}",
      compute_sha256(data),
      len(data),
    )
    # Upload compatibility must not weaken the strict validator's other callers.
    strict = validate_document_magic_bytes(data, f"image/{declared}")
    if actual == declared:
      assert strict is None
    else:
      assert re.search("matchar inte", strict or "")

  @pytest.mark.parametrize(("actual", "declared"), PAIRS)
  async def test_versions_using_the_detected_type(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, documents_owner: PinReads, actual: Any, declared: str
  ) -> None:
    data = receipt_image(actual)
    company, user = ids(tenant)
    original = await insert_document(session, tenant, None)
    new = await svc.create_new_version(session, user, company, str(original), {"name": f"receipt.{declared}", "buffer": data, "type": f"image/{declared}"})
    assert bucket.calls["upload"][0][1:3] == (data, f"image/{actual}")
    assert (new["mime_type"], new["sha256_hash"], new["file_name"], new["version"]) == (f"image/{actual}", compute_sha256(data), f"receipt.{declared}", 2)

  @pytest.mark.parametrize(
    ("data", "declared"),
    [
      (receipt_image("jpeg"), "application/pdf"),
      (pdf_buffer(), "image/png"),
      (receipt_image("png"), "image/svg+xml"),
      (receipt_image("webp"), "application/octet-stream"),
      (b"not an image", "image/png"),
      (bytes([0xFF, 0xD8]), "image/jpeg"),
      (b"GIF89a", "image/webp"),
    ],
  )
  async def test_rejects_incompatible_or_unrecognized_content(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, data: bytes, declared: str
  ) -> None:
    company, user = ids(tenant)
    with pytest.raises(Exception, match="matchar inte|kunde inte verifieras"):
      await svc.upload_document(session, user, company, {"name": "receipt", "buffer": data, "type": declared})
    assert bucket.calls["upload"] == []

  async def test_preserves_public_upload_size_and_declaration_checks(self) -> None:
    assert validate_document_file({"size": 0, "type": "image/jpeg"}) is not None
    assert validate_document_file({"size": MAX_SIZE + 1, "type": "image/png"}) is not None
    for declared in (None, "", "application/octet-stream", "image/gif", "image/svg+xml"):
      assert validate_document_file({"size": 100, "type": declared}) is not None, declared
    # The iPhone default is a document like any other picture.
    assert validate_document_file({"size": 100, "type": "image/heic"}) is None
    assert validate_document_file({"size": 100, "type": "image/heif"}) is None

  async def test_takes_the_type_from_the_extension_when_the_browser_declared_none(self) -> None:
    # declaredDocumentType is documents' (upload-types.ts); the document service re-exported it.
    d = documents.declared_document_type
    assert d({"name": "IMG_7484.heic", "type": ""}) == "image/heic"
    assert d({"name": "IMG_7484.HEIF", "type": None}) == "image/heif"
    assert d({"name": "kvitto.pdf"}) == "application/pdf"
    assert d({"name": "kvitto.pdf", "type": "image/jpeg"}) == "image/jpeg"
    assert d({"name": "okänd.xyz", "type": ""}) == ""
    assert d({"name": "IMG_7484.heic", "type": "application/octet-stream"}) == "image/heic"
    assert d({"name": "okänd.xyz", "type": "application/octet-stream"}) == "application/octet-stream"
    assert d({"name": None, "type": ""}) == ""

  @pytest.mark.parametrize(("actual", "declared"), PAIRS)
  async def test_completes_and_retries_with_canonical_storage_metadata(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, actual: Any, declared: str
  ) -> None:
    data = receipt_image(actual)
    company, user = ids(tenant)
    file_name = f"receipt.{declared}"
    permanent = build_reserved_document_storage_path(company, user, UPLOAD_ID, file_name)
    pending = build_pending_document_storage_path(company, user, UPLOAD_ID, file_name)
    bucket.objects[pending] = StoredBlob(data, f"image/{declared}")

    completed = await svc.complete_pending_document_upload(session, company, user, UPLOAD_ID, file_name, f"image/{declared}")
    assert completed.buffer == data
    assert bucket.calls["upload"] == [(permanent, data, f"image/{actual}", False)]
    assert (completed.document["id"], completed.document["file_name"], completed.document["mime_type"], completed.document["sha256_hash"]) == (
      UPLOAD_ID,
      file_name,
      f"image/{actual}",
      compute_sha256(data),
    )
    assert [pending] in bucket.calls["remove"]

    again = await svc.complete_pending_document_upload(session, company, user, UPLOAD_ID, file_name, f"image/{declared}")
    assert again.document == completed.document
    assert len(bucket.calls["upload"]) == 1

  async def test_keeps_a_finalized_object_on_an_insert_failure_and_resumes_without_pending_bytes(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    data = receipt_image("jpeg")
    company, user = ids(tenant)
    permanent = build_reserved_document_storage_path(company, user, UPLOAD_ID, "receipt.png")
    pending = build_pending_document_storage_path(company, user, UPLOAD_ID, "receipt.png")
    bucket.objects[pending] = StoredBlob(data, "image/png")
    fail_insert_once(monkeypatch, "08006", "connection lost")
    with pytest.raises(DatabaseError, match="connection lost"):
      await svc.complete_pending_document_upload(session, company, user, UPLOAD_ID, "receipt.png", "image/png")
    assert [permanent] not in bucket.calls["remove"]
    assert permanent in bucket.objects

    # The pending object has expired; the finalized permanent object is resumed.
    del bucket.objects[pending]
    completed = await svc.complete_pending_document_upload(session, company, user, UPLOAD_ID, "receipt.png", "image/png")
    assert completed.document["id"] == UPLOAD_ID
    assert completed.document["mime_type"] == "image/jpeg"
    assert len(bucket.calls["upload"]) == 1

  @pytest.mark.parametrize("reason", ["different bytes", "wrong MIME"])
  async def test_rejects_a_permanent_object_collision_without_deleting_it(self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, reason: str) -> None:
    data = receipt_image("jpeg")
    company, user = ids(tenant)
    permanent = build_reserved_document_storage_path(company, user, UPLOAD_ID, "receipt.png")
    pending = build_pending_document_storage_path(company, user, UPLOAD_ID, "receipt.png")
    bucket.objects[pending] = StoredBlob(data, "image/png")
    bucket.objects[permanent] = StoredBlob(
      receipt_image("png") if reason == "different bytes" else data, "image/png" if reason == "wrong MIME" else "image/jpeg"
    )
    with pytest.raises(RuntimeError, match="different file content|different content type"):
      await svc.complete_pending_document_upload(session, company, user, UPLOAD_ID, "receipt.png", "image/png")
    assert bucket.calls["remove"] == []
    assert await row(session, UPLOAD_ID) is None

  async def test_concurrent_signed_completions_converge_without_replacing_or_deleting_archived_bytes(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, uploaded: list[Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    data = receipt_image("jpeg")
    company, user = ids(tenant)
    pending = build_pending_document_storage_path(company, user, UPLOAD_ID, "receipt.png")
    permanent = build_reserved_document_storage_path(company, user, UPLOAD_ID, "receipt.png")
    bucket.objects[pending] = StoredBlob(data, "image/png")

    first = await svc.complete_pending_document_upload(session, company, user, UPLOAD_ID, "receipt.png", "image/png")

    # The second request read before the first inserted: no reserved row yet, the pending bytes still there.
    bucket.objects[pending] = StoredBlob(data, "image/png")
    original_find = svc._find_reserved_document
    finds: list[int] = []

    async def find(*args: Any) -> Any:
      finds.append(1)
      return None if len(finds) == 1 else await original_find(*args)

    monkeypatch.setattr(svc, "_find_reserved_document", find)
    second = await svc.complete_pending_document_upload(session, company, user, UPLOAD_ID, "receipt.png", "image/webp")

    assert first.document == second.document
    assert first.document["mime_type"] == "image/jpeg"
    assert first.document["sha256_hash"] == compute_sha256(data)
    assert list(bucket.objects) == [permanent]
    assert bucket.objects[permanent] == StoredBlob(data, "image/jpeg")
    assert len(bucket.calls["upload"]) == 2
    assert [permanent] not in bucket.calls["remove"]
    assert len(uploaded) == 1

  async def test_accepts_a_lost_final_upload_response_only_after_verifying_the_object(self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket) -> None:
    data = receipt_image("jpeg")
    company, user = ids(tenant)
    pending = build_pending_document_storage_path(company, user, UPLOAD_ID, "receipt.png")
    permanent = build_reserved_document_storage_path(company, user, UPLOAD_ID, "receipt.png")
    bucket.objects[pending] = StoredBlob(data, "image/png")

    def lost(path: str, body: bytes, content_type: str) -> str:
      bucket.objects[path] = StoredBlob(body, content_type)  # the write landed; only its response was lost
      return "response lost"

    bucket.on_upload = lost
    completed = await svc.complete_pending_document_upload(session, company, user, UPLOAD_ID, "receipt.png", "image/png")
    assert completed.buffer == data
    assert completed.document["id"] == UPLOAD_ID
    assert bucket.objects[permanent].type == "image/jpeg"

  async def test_does_not_delete_a_permanent_object_when_a_mismatching_completion_loses_a_race(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket
  ) -> None:
    company, user = ids(tenant)
    permanent = build_reserved_document_storage_path(company, user, UPLOAD_ID, "receipt.png")
    bucket.objects[permanent] = StoredBlob(receipt_image("jpeg"), "image/jpeg")  # already finalized; pending gone
    with pytest.raises(svc.DocumentServiceError) as refused:
      await svc.complete_pending_document_upload(session, company, user, UPLOAD_ID, "receipt.png", "application/pdf")
    assert refused.value.code == "DOC_UPLOAD_INVALID_CONTENT"
    assert bucket.calls["remove"] == []


# ── uploadDocument ──────────────────────────────────────────────────────────────────────────────────────────────────


class TestUploadDocument:
  async def test_computes_sha256_stores_metadata_emits_document_uploaded(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, uploaded: list[Any]
  ) -> None:
    company, user = ids(tenant)
    data = pdf_buffer("test content")
    doc = await svc.upload_document(session, user, company, {"name": "test.pdf", "buffer": data, "type": "application/pdf"})
    assert doc["file_name"] == "test.pdf"
    assert doc["sha256_hash"] == compute_sha256(data)
    assert len(uploaded) == 1
    assert (uploaded[0].document["id"], uploaded[0].user_id, uploaded[0].company_id) == (doc["id"], user, company)

  async def test_returns_the_existing_document_instead_of_storing_a_copy_when_dedupe_by_content_hits(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, uploaded: list[Any]
  ) -> None:
    company, user = ids(tenant)
    file = {"name": "kvitto.pdf", "buffer": pdf_buffer(), "type": "application/pdf"}
    original = await svc.upload_document(session, user, company, file)
    uploaded.clear()
    bucket.calls.clear()
    result = await svc.upload_document(session, user, company, file, {"dedupeByContent": True})
    assert result["id"] == original["id"]
    assert result["deduplicated"] is True
    # Nothing reaches storage and no document.uploaded fires: re-extraction must not run either.
    assert bucket.calls["upload"] == []
    assert uploaded == []

  async def test_rejects_when_the_dedupe_lookup_itself_fails_touching_nothing(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, uploaded: list[Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    company, user = ids(tenant)

    async def broken(*_: Any) -> Any:
      return None, _FakeDbError("08006", "connection reset")

    monkeypatch.setattr(svc, "_dedupe_hit", broken)
    with pytest.raises(RuntimeError, match="(?i)dedupe lookup failed"):
      await svc.upload_document(session, user, company, {"name": "kvitto.pdf", "buffer": pdf_buffer(), "type": "application/pdf"}, {"dedupeByContent": True})
    assert bucket.calls["upload"] == []
    assert uploaded == []

  async def test_stores_normally_when_dedupe_by_content_finds_no_match(self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket) -> None:
    company, user = ids(tenant)
    result = await svc.upload_document(
      session, user, company, {"name": "kvitto.pdf", "buffer": pdf_buffer(), "type": "application/pdf"}, {"dedupeByContent": True}
    )
    assert "deduplicated" not in result
    assert len(bucket.calls["upload"]) == 1

  async def test_stores_a_type_the_caller_already_knows_and_none_when_none_is_given(self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket) -> None:
    company, user = ids(tenant)
    typed = await svc.upload_document(
      session, user, company, {"name": "kontoutdrag.pdf", "buffer": pdf_buffer("a"), "type": "application/pdf"}, {"doc_type": "bank_statement"}
    )
    plain = await svc.upload_document(session, user, company, {"name": "kvitto.pdf", "buffer": pdf_buffer("b"), "type": "application/pdf"})
    assert (typed["doc_type"], plain["doc_type"]) == ("bank_statement", None)

  async def test_writes_to_the_company_scoped_key_not_the_legacy_uploader_scoped_key(self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket) -> None:
    company, user = ids(tenant)
    await svc.upload_document(session, user, company, {"name": "kvitto.pdf", "buffer": pdf_buffer(), "type": "application/pdf"})
    key = bucket.calls["upload"][0][0]
    assert re.fullmatch(rf"documents/{company}/{user}/\d+_kvitto\.pdf", key)
    assert not key.startswith(f"documents/{user}/")

  async def test_cleans_up_the_uploaded_object_when_the_record_insert_fails(self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket) -> None:
    company, _ = ids(tenant)
    # A user with no users row: the insert fails on its foreign key.
    with pytest.raises((RuntimeError, DatabaseError), match="Failed to create document record"):
      await svc.upload_document(session, str(uuid4()), company, {"name": "kvitto.pdf", "buffer": pdf_buffer(), "type": "application/pdf"})
    uploaded_key = bucket.calls["upload"][0][0]
    assert bucket.calls["remove"] == [[uploaded_key]]
    assert uploaded_key not in bucket.objects

  async def test_coalesces_concurrent_idempotent_uploads_on_one_immutable_document_row(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, uploaded: list[Any]
  ) -> None:
    company, user = ids(tenant)
    je1 = str(await insert_posted_journal_entry(session, tenant, voucher_number=1))
    je2 = str(await insert_posted_journal_entry(session, tenant, voucher_number=2))
    file = {"name": "kvitto.png", "buffer": receipt_image("jpeg"), "type": "image/png"}
    metadata = {"upload_source": "api", "journal_entry_id": je1, "idempotency_key": je1}
    before = await count_rows(session, tenant.company_id)

    documents_ = [
      await svc.upload_document(session, user, company, {**file, "type": "image/webp"}, metadata),
      await svc.upload_document(session, user, company, file, metadata),
    ]
    assert documents_[0]["id"] == documents_[1]["id"]
    assert await count_rows(session, tenant.company_id) == before + 1
    assert len(bucket.calls["upload"]) == 2
    assert bucket.calls["upload"][0][0] != bucket.calls["upload"][1][0]
    assert len(bucket.calls["remove"]) == 1
    assert len(uploaded) == 1

    other = await svc.upload_document(session, user, company, file, {**metadata, "journal_entry_id": je2, "idempotency_key": je2})
    assert other["id"] != documents_[0]["id"]
    assert await count_rows(session, tenant.company_id) == before + 2

    # A re-run of a verifikat-scoped import recognises exactly the rows it archived itself.
    archived = documents_[0]
    assert is_archived_for_own_journal_entry(company, archived) is True
    assert is_archived_for_own_journal_entry(company, other) is True
    assert is_archived_for_own_journal_entry(str(uuid4()), archived) is False
    assert is_archived_for_own_journal_entry(company, {**archived, "journal_entry_id": je2}) is False
    assert is_archived_for_own_journal_entry(company, {**archived, "id": str(uuid4())}) is False
    assert is_archived_for_own_journal_entry(company, {**archived, "journal_entry_id": None}) is False

  async def test_does_not_treat_a_non_unique_insert_error_as_an_idempotent_winner(self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket) -> None:
    company, _ = ids(tenant)
    je = str(await insert_posted_journal_entry(session, tenant, voucher_number=1))
    with pytest.raises((RuntimeError, DatabaseError), match="^Failed to create document record: .*foreign key"):
      await svc.upload_document(
        session,
        str(uuid4()),
        company,
        {"name": "kvitto.pdf", "buffer": pdf_buffer("retained receipt"), "type": "application/pdf"},
        {"journal_entry_id": je, "idempotency_key": je},
      )
    assert len(bucket.calls["remove"]) == 1

  @pytest.mark.parametrize("state", ["locked_at = now()", "is_closed = true, closed_at = now()"])
  async def test_throws_a_verifikat_in_a_locked_or_closed_year_as_doc_upload_period_locked_keeping_the_sqlstate_and_keeps_nothing(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, state: str
  ) -> None:
    company, user = ids(tenant)
    entry = str(await insert_posted_journal_entry(session, tenant, voucher_number=1))
    await session.execute(text(f"UPDATE fiscal_periods SET {state} WHERE id = :p"), {"p": tenant.fiscal_period_id})
    with pytest.raises(DatabaseError) as refused:
      await svc.upload_document(
        session, user, company, {"name": "kvitto.pdf", "buffer": pdf_buffer("closed year receipt"), "type": "application/pdf"}, {"journal_entry_id": entry}
      )
    assert refused.value.code == "P0001"
    assert is_period_lock_refusal(refused.value) is True
    assert classify_error(refused.value).code == "DOC_UPLOAD_PERIOD_LOCKED"
    registered = get_error_entry("DOC_UPLOAD_PERIOD_LOCKED")
    assert registered is not None
    assert get_error_message(refused.value) == registered.message_sv
    assert bucket.calls["remove"] == [[bucket.calls["upload"][0][0]]]


class TestUploadedSubscribersAndTheResponse:
  """deferUploadedEvent: Accounted handed the whole emit to after(), so no subscriber ran before the HTTP response.
  Fortknox enqueues one bookkeeping.emit_document_uploaded job on the request's JobQueueManager, flushed after the
  request commits (DECISIONS bookkeeping.api.12); the TS's scheduled after() task is that job, run here with its
  wire payload through the worker's encoder. The subscribers are plain in-transaction ones, as the TS's eventBus.on."""

  FILE = {"name": "kvitto.pdf", "buffer": pdf_buffer("receipt"), "type": "application/pdf"}

  async def test_awaits_subscribers_by_default(self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, job_queue_manager: Any) -> None:
    company, user = ids(tenant)
    order: list[str] = []

    async def slow(payload: Any, _session: Any) -> None:
      order.append("subscriber")

    unsubscribe = event_bus.on("document.uploaded", slow)
    try:
      await svc.upload_document(session, user, company, self.FILE)
      order.append("returned")
    finally:
      unsubscribe()
    assert order == ["subscriber", "returned"]
    assert deferred_emits(job_queue_manager) == []

  async def test_deferred_resolves_while_a_slow_subscriber_is_still_pending_and_the_subscriber_still_runs(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, job_queue_manager: Any, worker_session: AsyncSession
  ) -> None:
    company, user = ids(tenant)
    ran: list[Any] = []

    async def slow(payload: Any, _session: Any) -> None:
      ran.append(payload)

    unsubscribe = event_bus.on("document.uploaded", slow)
    try:
      doc = await svc.upload_document(session, user, company, self.FILE, {"deferUploadedEvent": True})
      # The caller has its row; the subscriber has not run.
      assert doc["file_name"] == "kvitto.pdf"
      assert ran == []
      [wire] = deferred_emits(job_queue_manager)
      await bookkeeping_jobs.emit_document_uploaded_after_commit(wire)
    finally:
      unsubscribe()
    assert len(ran) == 1
    assert (ran[0].document["id"], ran[0].user_id, ran[0].company_id) == (doc["id"], user, company)

  async def test_deferred_inside_a_request_hands_the_subscribers_on_and_runs_nothing_before_the_response(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, job_queue_manager: Any, worker_session: AsyncSession
  ) -> None:
    company, user = ids(tenant)
    calls: list[Any] = []

    def handler(payload: Any, _session: Any) -> None:
      calls.append(payload)

    unsubscribe = event_bus.on("document.uploaded", handler)
    try:
      await svc.upload_document(session, user, company, self.FILE, {"deferUploadedEvent": True})
      scheduled = deferred_emits(job_queue_manager)
      assert len(scheduled) == 1
      assert [job[0] for job in job_queue_manager._enqueued_jobs] == [svc.EMIT_UPLOADED_ACTOR]
      assert calls == []
      await bookkeeping_jobs.emit_document_uploaded_after_commit(scheduled[0])
    finally:
      unsubscribe()
    assert len(calls) == 1

  async def test_deferred_a_throwing_subscriber_is_logged_does_not_fail_the_upload_and_does_not_starve_the_others(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, job_queue_manager: Any, worker_session: AsyncSession
  ) -> None:
    company, user = ids(tenant)
    healthy: list[Any] = []

    async def extraction_handler(payload: Any, _session: Any) -> None:
      raise RuntimeError("model call failed")

    def ok(payload: Any, _session: Any) -> None:
      healthy.append(payload)

    off = [event_bus.on("document.uploaded", extraction_handler), event_bus.on("document.uploaded", ok)]
    try:
      doc = await svc.upload_document(session, user, company, self.FILE, {"deferUploadedEvent": True})
      assert healthy == []
      with capture_logs() as logs:
        for wire in deferred_emits(job_queue_manager):
          await bookkeeping_jobs.emit_document_uploaded_after_commit(wire)
    finally:
      for unsubscribe in off:
        unsubscribe()
    assert doc["file_name"] == "kvitto.pdf"
    assert len(healthy) == 1
    logged = json.dumps(logs, default=str)
    assert "handler failed" in logged
    assert "document.uploaded" in logged
    assert company in logged

  async def test_deferred_a_failing_emit_is_logged_and_never_raises(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, job_queue_manager: Any, worker_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # announceDocumentUploaded's run() catch: the job never raises (a retry would rerun the paid extraction).
    company, user = ids(tenant)
    doc = await svc.upload_document(session, user, company, self.FILE, {"deferUploadedEvent": True})

    async def broken(*_: Any, **__: Any) -> None:
      raise RuntimeError("bus down")

    monkeypatch.setattr(event_bus, "emit", broken)
    with capture_logs() as logs:
      for wire in deferred_emits(job_queue_manager):
        await bookkeeping_jobs.emit_document_uploaded_after_commit(wire)
    logged = json.dumps(logs, default=str)
    assert "deferred document.uploaded emit failed" in logged
    assert doc["id"] in logged
    assert company in logged

  async def test_checks_the_documents_bucket_once_per_process_not_once_per_upload(self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket) -> None:
    company, user = ids(tenant)
    for n in range(3):
      await svc.upload_document(session, user, company, {**self.FILE, "buffer": pdf_buffer(f"receipt {n}")})
    assert bucket.ensure_calls == 1


# ── model-free signed document uploads ──────────────────────────────────────────────────────────────────────────────


def _iso(ms: int) -> str:
  return svc._iso_ms(ms)


NOW = 1785751200000  # Date.parse('2026-08-03T10:00:00.000Z')


class TestFindPendingDocumentUploadName:
  """crm#1474: complete with only upload_id. The reservation already knows the name: the completed row once completed,
  the object key before that."""

  async def find(self, session: AsyncSession, tenant: Seeded, upload_id: str = UPLOAD_ID) -> Any:
    return await svc.find_pending_document_upload_name(session, *ids(tenant), upload_id)

  async def test_reads_the_name_and_stored_type_off_the_completed_row(self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket) -> None:
    company, user = ids(tenant)
    bucket.objects[build_pending_document_storage_path(company, user, UPLOAD_ID, "invoice.pdf")] = StoredBlob(pdf_buffer(), "")
    await svc.complete_pending_document_upload(session, company, user, UPLOAD_ID, "invoice.pdf", "application/pdf")
    bucket.calls.clear()
    assert await self.find(session, tenant) == {"fileName": "invoice.pdf", "mimeType": "application/pdf"}
    assert bucket.calls["list"] == []

  async def test_reads_the_sanitized_name_out_of_the_pending_object_key(self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket) -> None:
    company, user = ids(tenant)
    bucket.listing = [ListedObject(f"{UPLOAD_ID}_Leverant_r_faktura.pdf", "obj-1", None)]
    assert await self.find(session, tenant) == {"fileName": "Leverant_r_faktura.pdf", "mimeType": None}
    assert bucket.calls["list"] == [(f"documents/{company}/{user}/pending", 10, 0, f"{UPLOAD_ID}_")]
    # The name rebuilds the very key the bytes were PUT to.
    assert (
      build_pending_document_storage_path(company, user, UPLOAD_ID, "Leverant_r_faktura.pdf")
      == f"documents/{company}/{user}/pending/{UPLOAD_ID}_Leverant_r_faktura.pdf"
    )

  async def test_falls_back_to_the_permanent_key_and_answers_none_when_no_object_carries_the_upload_id(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket
  ) -> None:
    company, user = ids(tenant)
    bucket.on_list = lambda folder: [] if folder.endswith("/pending") else [ListedObject(f"{UPLOAD_ID}_kvitto.png", "obj-2", None)]
    assert await self.find(session, tenant) == {"fileName": "kvitto.png", "mimeType": None}
    assert bucket.calls["list"][-1] == (f"documents/{company}/{user}", 10, 0, f"{UPLOAD_ID}_")
    # A folder entry (no id) is not an upload.
    bucket.on_list = lambda _folder: [ListedObject(f"{UPLOAD_ID}_folder", None, None)]
    assert await self.find(session, tenant) is None

  async def test_answers_none_for_an_upload_id_in_any_other_form_than_the_server_issues_without_a_lookup(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def lookup(*_: Any) -> Any:
      raise AssertionError("looked the reservation up")

    monkeypatch.setattr(svc, "_find_reserved_document", lookup)
    for given in ("upload-1", f"{UPLOAD_ID}_x", f"x{UPLOAD_ID}"):
      assert await self.find(session, tenant, given) is None
    assert bucket.calls["list"] == []


class TestModelFreeSignedDocumentUploads:
  async def test_creates_a_company_scoped_signed_upload_reservation_with_a_two_hour_expiry(
    self, tenant: Seeded, bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    company, user = ids(tenant)
    signed: list[str] = []

    async def sign(path: str) -> tuple[str | None, str | None]:
      signed.append(path)
      return "https://storage.example/upload?token=signed", None

    monkeypatch.setattr(svc.bucket_module, "create_signed_upload_url", sign)
    reservation = await svc.create_pending_document_upload(company, user, UPLOAD_ID, "Leverantör faktura.pdf", NOW)
    assert signed == [f"documents/{company}/{user}/pending/{UPLOAD_ID}_Leverant_r_faktura.pdf"]
    assert reservation == {
      "uploadId": UPLOAD_ID,
      "signedUrl": "https://storage.example/upload?token=signed",
      "expiresAt": _iso(NOW + SIGNED_DOCUMENT_UPLOAD_TTL_MS),
    }
    assert _iso(NOW) == "2026-08-03T10:00:00.000Z"

  async def test_adopts_uploaded_bytes_under_the_reserved_uuid_and_permanent_worm_path(self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket) -> None:
    company, user = ids(tenant)
    data = pdf_buffer("presigned upload")
    bucket.objects[build_pending_document_storage_path(company, user, UPLOAD_ID, "invoice.pdf")] = StoredBlob(data, "")
    completed = await svc.complete_pending_document_upload(session, company, user, UPLOAD_ID, "invoice.pdf", "application/pdf")
    assert completed.document["id"] == UPLOAD_ID
    assert bucket.calls["upload"] == [(build_reserved_document_storage_path(company, user, UPLOAD_ID, "invoice.pdf"), data, "application/pdf", False)]

  async def test_returns_the_existing_immutable_document_on_retry_after_verifying_its_hash(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket
  ) -> None:
    company, user = ids(tenant)
    data = pdf_buffer("already complete")
    bucket.objects[build_pending_document_storage_path(company, user, UPLOAD_ID, "invoice.pdf")] = StoredBlob(data, "")
    first = await svc.complete_pending_document_upload(session, company, user, UPLOAD_ID, "invoice.pdf", "application/pdf")
    uploads = len(bucket.calls["upload"])
    again = await svc.complete_pending_document_upload(session, company, user, UPLOAD_ID, "invoice.pdf", "application/pdf")
    assert again.document == first.document
    assert len(bucket.calls["upload"]) == uploads

  async def test_removes_corrupt_pending_bytes_before_rejecting_completion(self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket) -> None:
    company, user = ids(tenant)
    pending = build_pending_document_storage_path(company, user, UPLOAD_ID, "invoice.pdf")
    bucket.objects[pending] = StoredBlob(b"not a pdf", "")
    with pytest.raises(svc.DocumentServiceError) as refused:
      await svc.complete_pending_document_upload(session, company, user, UPLOAD_ID, "invoice.pdf", "application/pdf")
    assert refused.value.code == "DOC_UPLOAD_INVALID_CONTENT"
    assert re.search("kunde inte verifieras", str(refused.value))
    assert re.search("kunde inte verifieras", refused.value.message_sv)
    assert [pending] in bucket.calls["remove"]

  async def test_codes_an_empty_pending_object_as_doc_upload_empty_and_removes_it(self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket) -> None:
    company, user = ids(tenant)
    pending = build_pending_document_storage_path(company, user, UPLOAD_ID, "invoice.pdf")
    bucket.objects[pending] = StoredBlob(b"", "")
    with pytest.raises(svc.DocumentServiceError) as refused:
      await svc.complete_pending_document_upload(session, company, user, UPLOAD_ID, "invoice.pdf", "application/pdf")
    assert refused.value.code == "DOC_UPLOAD_EMPTY"
    assert [pending] in bucket.calls["remove"]

  async def test_stamps_upload_source_api_by_default(self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket) -> None:
    company, user = ids(tenant)
    bucket.objects[build_pending_document_storage_path(company, user, UPLOAD_ID, "invoice.pdf")] = StoredBlob(pdf_buffer("api upload"), "")
    completed = await svc.complete_pending_document_upload(session, company, user, UPLOAD_ID, "invoice.pdf", "application/pdf")
    assert completed.document["upload_source"] == "api"

  async def test_stamps_upload_source_file_upload_for_the_browser_direct_to_storage_path(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    company, user = ids(tenant)
    bucket.objects[build_pending_document_storage_path(company, user, UPLOAD_ID, "invoice.pdf")] = StoredBlob(pdf_buffer("browser upload"), "")
    lookups: list[int] = []
    original = svc._dedupe_hit

    async def spy(*args: Any) -> Any:
      lookups.append(1)
      return await original(*args)

    monkeypatch.setattr(svc, "_dedupe_hit", spy)
    completed = await svc.complete_pending_document_upload(
      session, company, user, UPLOAD_ID, "invoice.pdf", "application/pdf", None, {"uploadSource": "file_upload"}
    )
    assert completed.document["upload_source"] == "file_upload"
    # No content-dedupe lookup unless asked for.
    assert lookups == []

  async def test_opt_in_content_dedupe_returns_the_existing_document_and_removes_the_pending_object(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket
  ) -> None:
    company, user = ids(tenant)
    data = pdf_buffer("already archived")
    existing = await svc.upload_document(session, user, company, {"name": "invoice.pdf", "buffer": data, "type": "application/pdf"})
    pending = build_pending_document_storage_path(company, user, UPLOAD_ID, "invoice.pdf")
    bucket.objects[pending] = StoredBlob(data, "")
    uploads = len(bucket.calls["upload"])
    completed = await svc.complete_pending_document_upload(session, company, user, UPLOAD_ID, "invoice.pdf", "application/pdf", None, {"dedupeByContent": True})
    assert completed.document["id"] == existing["id"]
    assert completed.document["deduplicated"] is True
    assert [pending] in bucket.calls["remove"]
    # Never an insert, never a permanent object.
    assert len(bucket.calls["upload"]) == uploads
    assert await row(session, UPLOAD_ID) is None

  async def test_keeps_the_sqlstate_on_a_rejected_document_insert_so_callers_can_map_the_denial(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket
  ) -> None:
    company, _ = ids(tenant)
    stranger = str(uuid4())  # no users row: the insert is refused (23503; Accounted's viewer got RLS's 42501)
    bucket.objects[build_pending_document_storage_path(company, stranger, UPLOAD_ID, "invoice.pdf")] = StoredBlob(pdf_buffer("viewer upload"), "")
    with pytest.raises(DatabaseError) as refused:
      await svc.complete_pending_document_upload(session, company, stranger, UPLOAD_ID, "invoice.pdf", "application/pdf")
    assert refused.value.code == "23503"
    # Another completion can still reference the shared permanent key: retained for a retry.
    assert bucket.calls["remove"] == []

  async def test_codes_a_missing_or_expired_reservation_as_document_upload_not_found(self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket) -> None:
    company, user = ids(tenant)
    with pytest.raises(Exception, match="not found or has expired") as refused:
      await svc.complete_pending_document_upload(session, company, user, UPLOAD_ID, "invoice.pdf", "application/pdf")
    assert getattr(refused.value, "code", None) == "DOCUMENT_UPLOAD_NOT_FOUND"

  async def test_cleans_only_expired_pending_objects_in_a_bounded_company_and_user_prefix(self, tenant: Seeded, bucket: FakeBucket) -> None:
    company, user = ids(tenant)
    bucket.listing = [
      ListedObject(f"{UPLOAD_ID}_old.pdf", "old-object", _iso(NOW - PENDING_DOCUMENT_UPLOAD_RETENTION_MS - 1)),
      ListedObject(f"{UPLOAD_ID}_new.pdf", "new-object", _iso(NOW - 60_000)),
    ]
    removed = await svc.cleanup_expired_pending_document_uploads(company, user, NOW)
    assert bucket.calls["list"] == [(f"documents/{company}/{user}/pending", 100, 0, None)]
    assert bucket.calls["remove"] == [[f"documents/{company}/{user}/pending/{UPLOAD_ID}_old.pdf"]]
    assert removed == 1

  async def test_the_bucket_lists_a_prefix_in_name_order(self, tmp_path: Path) -> None:
    # The TS asserted `sortBy: name` on the list call; the port's bucket has one order of its own.
    store = LocalDocumentsBucket(LocalFileStorage(tmp_path))
    for name in ("b.pdf", "a.pdf"):
      await store.upload(f"documents/c/u/pending/{name}", b"x", "application/pdf")
    os.utime(store._file("documents/c/u/pending/b.pdf"), (1, 1))
    items, error = await store.list("documents/c/u/pending", limit=100)
    assert error is None
    assert [item.name for item in items or []] == ["a.pdf", "b.pdf"]


# ── createNewVersion ────────────────────────────────────────────────────────────────────────────────────────────────


class TestCreateNewVersion:
  async def test_increments_version_and_supersedes_previous(self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, documents_owner: PinReads) -> None:
    company, user = ids(tenant)
    original = str(await insert_document(session, tenant, None))
    new = await svc.create_new_version(
      session, user, company, original, {"name": "test-v2.pdf", "buffer": pdf_buffer("new content"), "type": "application/pdf"}
    )
    assert new["version"] == 2
    assert new["original_id"] == original
    assert new["is_current_version"] is True
    previous = await row(session, original)
    assert previous is not None
    assert previous["is_current_version"] is False

  async def test_writes_the_new_version_under_the_original_document_company_prefix(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, documents_owner: PinReads
  ) -> None:
    company, user = ids(tenant)
    original = str(await insert_document(session, tenant, None))
    await svc.create_new_version(session, user, company, original, {"name": "test-v2.pdf", "buffer": pdf_buffer("new content"), "type": "application/pdf"})
    assert re.fullmatch(rf"documents/{company}/{user}/\d+_test-v2\.pdf", bucket.calls["upload"][0][0])

  async def test_refuses_to_upload_when_the_original_document_cannot_be_resolved(self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket) -> None:
    company, user = ids(tenant)
    with pytest.raises(RuntimeError, match="original document not found"):
      await svc.create_new_version(
        session, user, company, str(uuid4()), {"name": "test-v2.pdf", "buffer": pdf_buffer("new content"), "type": "application/pdf"}
      )
    assert bucket.calls["upload"] == []

  async def test_cleans_up_the_uploaded_object_when_the_version_rpc_fails(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    company, user = ids(tenant)
    original = str(await insert_document(session, tenant, None))

    async def exploded(*_: Any) -> Any:
      raise RuntimeError("rpc exploded")

    monkeypatch.setattr(documents, "create_document_version", exploded)
    with pytest.raises(RuntimeError, match="Failed to create new version: rpc exploded"):
      await svc.create_new_version(session, user, company, original, {"name": "test-v2.pdf", "buffer": pdf_buffer("new content"), "type": "application/pdf"})
    uploaded_key = bucket.calls["upload"][0][0]
    assert bucket.calls["remove"] == [[uploaded_key]]


# ── dual-layout read helpers ────────────────────────────────────────────────────────────────────────────────────────

COMPANY = "company-1"
LEGACY = "documents/user-1/1_a.pdf"
SCOPED = f"documents/{COMPANY}/user-1/1_a.pdf"


class TestDualLayoutReadHelpers:
  async def test_download_document_object_falls_back_to_the_company_scoped_key(self, bucket: FakeBucket) -> None:
    bucket.objects[SCOPED] = StoredBlob(b"ok")
    result = await svc.download_document_object(LEGACY, COMPANY)
    assert result.data == b"ok"
    assert result.resolved_path == SCOPED
    assert bucket.calls["download"] == [LEGACY, SCOPED]

  async def test_download_document_object_never_falls_back_from_a_company_scoped_key_to_another_folder(self, bucket: FakeBucket) -> None:
    bucket.objects[LEGACY] = StoredBlob(b"ok")
    assert (await svc.download_document_object(SCOPED, COMPANY)).resolved_path is None
    assert bucket.calls["download"] == [SCOPED]

  async def test_download_document_object_reports_the_stored_pointer_error_when_both_fail(self, bucket: FakeBucket) -> None:
    bucket.on_download = lambda path: (None, f"missing:{path}")
    result = await svc.download_document_object(LEGACY, COMPANY)
    assert result.data is None
    assert result.resolved_path is None
    assert result.error == f"missing:{LEGACY}"
    # Every key's answer, for a caller that must know all of them said "not found".
    assert [e["message"] for e in result.errors] == [f"missing:{LEGACY}", f"missing:{SCOPED}"]


# ── deleteDocument ──────────────────────────────────────────────────────────────────────────────────────────────────


async def loose_document(session: AsyncSession, t: Seeded, storage_path: str | None = None) -> str:
  document_id = await insert_document(session, t, None)
  if storage_path is not None:
    await session.execute(text("UPDATE document_attachments SET storage_path = :p WHERE id = :id"), {"p": storage_path, "id": document_id})
  return str(document_id)


class TestDeleteDocument:
  async def test_removes_both_key_layouts_so_no_readable_orphan_copy_survives(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, documents_owner: PinReads, job_queue_manager: Any, worker_session: AsyncSession
  ) -> None:
    company, user = ids(tenant)
    legacy = f"documents/{user}/1_a.pdf"
    document_id = await loose_document(session, tenant, legacy)
    result = await svc.delete_document(session, company, document_id)
    assert result["ok"] is True
    assert await row(session, document_id) is None
    # Accounted removed the objects only after its row DELETE had committed: here a job flushed after the commit.
    paths = [legacy, f"documents/{company}/{user}/1_a.pdf", f"previews/{company}/{document_id}-v1.jpg"]
    assert bucket.calls["remove"] == []
    assert enqueued(job_queue_manager, svc.REMOVE_DELETED_OBJECTS_ACTOR) == [(company, document_id, paths)]
    assert await bookkeeping_jobs.remove_deleted_document_objects(company, document_id, paths) is True
    assert bucket.calls["remove"] == [paths]

  async def test_removes_the_legacy_key_a_repointed_row_was_copied_from(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, documents_owner: PinReads
  ) -> None:
    # Fortknox-only, as the next two: the TS suite covers the stored-key half only. No job queue here: removed at once.
    company, user = ids(tenant)
    scoped = f"documents/{company}/{user}/1_a.pdf"
    document_id = await loose_document(session, tenant, scoped)
    assert (await svc.delete_document(session, company, document_id))["ok"] is True
    assert bucket.calls["remove"] == [[scoped, f"documents/{user}/1_a.pdf", f"previews/{company}/{document_id}-v1.jpg"]]

  async def test_keeps_a_file_another_row_still_names(self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, documents_owner: PinReads) -> None:
    company, user = ids(tenant)
    legacy = f"documents/{user}/1_a.pdf"
    document_id, other = await loose_document(session, tenant, legacy), await loose_document(session, tenant, legacy)
    assert (await svc.delete_document(session, company, document_id))["ok"] is True
    assert await row(session, other) is not None
    assert bucket.calls["remove"] == [[f"documents/{company}/{user}/1_a.pdf", f"previews/{company}/{document_id}-v1.jpg"]]

  async def test_keeps_the_file_when_the_rows_naming_it_cannot_be_read(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, documents_owner: PinReads, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    company, user = ids(tenant)
    document_id = await loose_document(session, tenant, f"documents/{user}/1_a.pdf")
    original = session.execute

    async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
      if "WHERE storage_path = ANY" in str(statement):
        return await original(text("SELECT 1 / 0"))
      return await original(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", execute)
    assert (await svc.delete_document(session, company, document_id))["ok"] is True
    assert bucket.calls["remove"] == [[f"previews/{company}/{document_id}-v1.jpg"]]

  async def test_a_rolled_back_delete_keeps_the_storage_objects(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, documents_owner: PinReads, job_queue_manager: Any, worker_session: AsyncSession
  ) -> None:
    # Fortknox-only: the request transaction rolled back after the job was enqueued, so the row is still there.
    company, user = ids(tenant)
    document_id = await loose_document(session, tenant, f"documents/{company}/{user}/1_a.pdf")
    async with session.begin_nested() as rolled_back:
      assert (await svc.delete_document(session, company, document_id))["ok"] is True
      await rolled_back.rollback()
    assert await row(session, document_id) is not None
    [(job_company, job_document, paths)] = enqueued(job_queue_manager, svc.REMOVE_DELETED_OBJECTS_ACTOR)
    assert await bookkeeping_jobs.remove_deleted_document_objects(job_company, job_document, paths) is False
    assert bucket.calls["remove"] == []

  async def test_does_not_touch_storage_when_the_company_filtered_fetch_finds_nothing(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, job_queue_manager: Any
  ) -> None:
    other = await seed_company(session)
    document_id = await loose_document(session, other)
    result = await svc.delete_document(session, str(tenant.company_id), document_id)
    assert result == {"ok": False, "reason": "not_found", "status": 404, "message": "Underlaget hittades inte."}
    assert bucket.calls["remove"] == []
    assert enqueued(job_queue_manager, svc.REMOVE_DELETED_OBJECTS_ACTOR) == []
    assert await row(session, document_id) is not None

  async def test_refuses_to_delete_a_document_linked_to_a_journal_entry(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, documents_owner: PinReads
  ) -> None:
    entry = await insert_posted_journal_entry(session, tenant, voucher_number=1)
    document_id = str(await insert_document(session, tenant, entry))
    result = await svc.delete_document(session, str(tenant.company_id), document_id)
    assert (result["ok"], result["reason"], result["status"]) == (False, "linked_to_entry", 409)
    assert bucket.calls["remove"] == []

  @pytest.mark.parametrize(
    "refusal",
    [
      # block_document_deletion() spells the law without its umlaut.
      "posted",
      "within 7-year retention period",
    ],
  )
  async def test_keeps_the_storage_objects_when_the_db_row_delete_is_blocked_by_the_trigger(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, documents_owner: PinReads, monkeypatch: pytest.MonkeyPatch, refusal: str
  ) -> None:
    document_id = await loose_document(session, tenant)
    # The fetch saw no verifikat; the retention trigger refuses at the delete (a link made in between).
    monkeypatch.setattr(documents, "can_delete_document", lambda doc: True)
    monkeypatch.setattr(documents, "document_delete_refusal", lambda doc, pins: None)
    if refusal == "posted":
      entry = await insert_posted_journal_entry(session, tenant, voucher_number=1)
    else:
      entry = await insert_draft_journal_entry(session, tenant)
      await session.execute(text("UPDATE fiscal_periods SET retention_expires_at = CURRENT_DATE + 365 WHERE id = :p"), {"p": tenant.fiscal_period_id})
    await session.execute(text("UPDATE document_attachments SET journal_entry_id = :e WHERE id = :id"), {"e": entry, "id": document_id})
    result = await svc.delete_document(session, str(tenant.company_id), document_id)
    assert (result["ok"], result["reason"], result["status"], result["code"], result["block"]) == (
      False,
      "linked_to_entry",
      409,
      "DOC_DELETE_LINKED",
      "verifikat",
    )
    assert result["message"] == "Underlaget kan inte tas bort på grund av Bokföringslagens bevarandekrav (7 kap 2§)."
    assert bucket.calls["remove"] == []

  @pytest.mark.parametrize(
    ("pin", "code", "block", "says"),
    [
      ("supplier_invoice", "DOC_DELETE_SUPPLIER_INVOICE_UNDERLAG", "supplier_invoice", "leverantörsfaktura"),
      ("expense_claim", "DOC_DELETE_EXPENSE_CLAIM_UNDERLAG", "expense_claim", "utlägg"),
      ("inbox_file", "DOC_DELETE_BOOKED_INBOX_ITEM", "booked_inbox_item", "mottagen faktura"),
      ("inbox_xml", "DOC_DELETE_BOOKED_INBOX_ITEM", "booked_inbox_item", "i det skick det togs emot"),
      ("bank_transaction", "DOCUMENT_DELETE_BLOCKED_BY_TRANSACTION", "bank_transaction", "banktransaktion"),
    ],
  )
  async def test_refuses_a_pinned_document_with_a_409_and_a_swedish_sentence_deleting_nothing(
    self,
    session: AsyncSession,
    tenant: Seeded,
    bucket: FakeBucket,
    documents_owner: PinReads,
    monkeypatch: pytest.MonkeyPatch,
    pin: str,
    code: str,
    block: str,
    says: str,
  ) -> None:
    document_id = await loose_document(session, tenant)
    pins = {
      "supplier_invoice": documents.DocumentDeletePins(supplier_invoice=True),
      "expense_claim": documents.DocumentDeletePins(expense_claim=True),
      "inbox_file": documents.DocumentDeletePins(inbox_items=[{"created_journal_entry_id": "je-1", "created_supplier_invoice_id": None}]),
      "inbox_xml": documents.DocumentDeletePins(inbox_items=[{"created_journal_entry_id": None, "created_supplier_invoice_id": "si-1"}]),
      "bank_transaction": documents.DocumentDeletePins(bank_transaction=True),
    }[pin]

    async def read(*_: Any) -> Any:
      return pins

    # The pin rows themselves are documents' (readDocumentDeletePins, test_pg ports on port/documents); here their reading.
    monkeypatch.setattr(documents, "read_document_delete_pins", read)
    result = await svc.delete_document(session, str(tenant.company_id), document_id)
    assert (result["ok"], result["reason"], result["status"], result["code"], result["block"]) == (False, "pinned", 409, code, block)
    assert says in result["message"]
    assert bucket.calls["remove"] == []
    assert await row(session, document_id) is not None

  async def test_reads_the_pins_scoped_to_the_company_with_the_peppol_xml_read_through_channel_context(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, documents_owner: PinReads, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    document_id = await loose_document(session, tenant)
    reads: list[tuple[str, str, Any]] = []
    original = documents_repository.fetch

    async def fetch(s: AsyncSession, sql: str, params: dict[str, Any] | None = None) -> Any:
      table = re.search(r"FROM (\w+)", sql)
      reads.append((table.group(1) if table else "", sql, (params or {}).get("c")))
      return await original(s, sql, params)

    monkeypatch.setattr(documents_repository, "fetch", fetch)
    result = await svc.delete_document(session, str(tenant.company_id), document_id)
    assert result["ok"] is True
    assert [table for table, _, _ in reads] == [
      "supplier_invoices",
      "expense_claims",
      "transactions",
      "invoice_inbox_items",
      "invoice_inbox_items",
      "signing_requests",
    ]
    assert all("company_id = CAST(:c AS uuid)" in sql and company == str(tenant.company_id) for _, sql, company in reads)
    assert "channel_context->>'peppol_xml_document_id' = CAST(:d AS text)" in reads[4][1]

  async def test_lets_the_files_of_an_inbox_item_that_was_never_booked_go(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, documents_owner: PinReads, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    document_id = await loose_document(session, tenant)

    async def read(*_: Any) -> Any:
      return documents.DocumentDeletePins(inbox_items=[{"created_journal_entry_id": None, "created_supplier_invoice_id": None}])

    monkeypatch.setattr(documents, "read_document_delete_pins", read)
    assert (await svc.delete_document(session, str(tenant.company_id), document_id))["ok"] is True

  async def test_throws_deleting_nothing_when_a_pin_cannot_be_read(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, documents_owner: PinReads, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    document_id = await loose_document(session, tenant)

    async def read(*_: Any) -> Any:
      from api.common.db_error import db_error

      raise db_error({"message": "canceling statement due to statement timeout", "code": "57014"}, None)

    monkeypatch.setattr(documents, "read_document_delete_pins", read)
    with pytest.raises(DatabaseError) as refused:
      await svc.delete_document(session, str(tenant.company_id), document_id)
    assert refused.value.code == "57014"
    assert bucket.calls["remove"] == []
    assert await row(session, document_id) is not None

  async def test_reads_no_pins_for_a_document_a_verifikat_line_holds(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, documents_owner: PinReads, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    entry = await insert_posted_journal_entry(session, tenant, voucher_number=1)
    line = await scalar(session, "SELECT id FROM journal_entry_lines WHERE journal_entry_id = :e LIMIT 1", e=entry)
    document_id = await loose_document(session, tenant)
    async with session.begin_nested():
      await session.execute(text("UPDATE document_attachments SET journal_entry_line_id = :l WHERE id = :id"), {"l": line, "id": document_id})
    reads: list[int] = []

    async def read(*_: Any) -> Any:
      reads.append(1)
      return documents.DocumentDeletePins()

    monkeypatch.setattr(documents, "read_document_delete_pins", read)
    result = await svc.delete_document(session, str(tenant.company_id), document_id)
    assert (result["ok"], result["reason"], result["code"], result["block"]) == (False, "linked_to_entry", "DOC_DELETE_LINKED", "verifikat")
    assert reads == []


class TestTheInboxItemTheDocumentAloneStoodFor:
  """crm#1565: the foreign key only nulled the item's document_id, so a "Väntar på dig" item with a reading and no
  underlag stayed behind."""

  async def item(self, session: AsyncSession, t: Seeded, document_id: str, xml_document_id: str | None = None) -> str:
    context = json.dumps({"peppol_xml_document_id": xml_document_id}) if xml_document_id else None
    return str(
      await scalar(
        session,
        """
          INSERT INTO invoice_inbox_items (company_id, user_id, document_id, status, source, channel_context)
          VALUES (:c, :u, CAST(:d AS uuid), 'received', 'upload', CAST(CAST(:x AS text) AS jsonb)) RETURNING id
        """,
        c=t.company_id,
        u=t.user_id,
        d=document_id,
        x=context,
      )
    )

  async def exists(self, session: AsyncSession, item_id: str) -> bool:
    return bool(await scalar(session, "SELECT count(*) FROM invoice_inbox_items WHERE id = CAST(:i AS uuid)", i=item_id))

  async def test_goes_with_the_document(self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket) -> None:
    document_id = await loose_document(session, tenant)
    item, other = await self.item(session, tenant, document_id), await self.item(session, tenant, await loose_document(session, tenant))
    result = await svc.delete_document(session, str(tenant.company_id), document_id)
    assert (result["ok"], result["discardedInboxItemIds"]) == (True, [item])
    assert await self.exists(session, item) is False
    assert await self.exists(session, other) is True

  @pytest.mark.parametrize("column", ["created_journal_entry_id", "document_id"])
  async def test_stays_when_it_was_booked_or_given_another_file_since_the_pins_were_read(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch, column: str
  ) -> None:
    # The TS asserted the guards on the DELETE's filters; here the item changes between the read and the delete.
    document_id = await loose_document(session, tenant)
    item = await self.item(session, tenant, document_id)
    booked = column == "created_journal_entry_id"
    value = await insert_posted_journal_entry(session, tenant, voucher_number=1) if booked else await loose_document(session, tenant)
    original = documents.read_document_delete_pins

    async def read(*args: Any) -> Any:
      pins = await original(*args)
      await session.execute(text(f"UPDATE invoice_inbox_items SET {column} = CAST(:v AS uuid) WHERE id = CAST(:i AS uuid)"), {"v": str(value), "i": item})
      return pins

    monkeypatch.setattr(documents, "read_document_delete_pins", read)
    result = await svc.delete_document(session, str(tenant.company_id), document_id)
    assert (result["ok"], result["discardedInboxItemIds"]) == (True, [item])
    assert await self.exists(session, item) is True

  async def test_keeps_an_e_invoice_item_that_still_has_its_received_xml(self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket) -> None:
    document_id = await loose_document(session, tenant)
    item = await self.item(session, tenant, document_id, await loose_document(session, tenant))
    result = await svc.delete_document(session, str(tenant.company_id), document_id)
    assert (result["ok"], result["discardedInboxItemIds"]) == (True, [])
    assert await row(session, document_id) is None
    assert await self.exists(session, item) is True

  async def test_keeps_the_item_when_the_document_cannot_go_a_verifikat_holds_it(self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket) -> None:
    entry = await insert_posted_journal_entry(session, tenant, voucher_number=1)
    document_id = str(await insert_document(session, tenant, entry))
    item = await self.item(session, tenant, document_id)
    result = await svc.delete_document(session, str(tenant.company_id), document_id)
    assert (result["ok"], result["reason"], result["block"], result["status"]) == (False, "linked_to_entry", "verifikat", 409)
    assert await row(session, document_id) is not None
    assert await self.exists(session, item) is True

  async def test_keeps_the_item_when_the_database_trigger_refuses_the_document_delete(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    document_id = await loose_document(session, tenant)
    item = await self.item(session, tenant, document_id)
    entry = await insert_posted_journal_entry(session, tenant, voucher_number=1)
    original = documents.read_document_delete_pins

    async def read(*args: Any) -> Any:
      pins = await original(*args)
      await session.execute(text("UPDATE document_attachments SET journal_entry_id = :e WHERE id = CAST(:id AS uuid)"), {"e": entry, "id": document_id})
      return pins

    monkeypatch.setattr(documents, "read_document_delete_pins", read)
    result = await svc.delete_document(session, str(tenant.company_id), document_id)
    assert (result["ok"], result["reason"]) == (False, "linked_to_entry")
    assert await self.exists(session, item) is True

  async def test_still_answers_the_document_delete_as_done_when_the_item_cannot_be_removed(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket
  ) -> None:
    document_id = await loose_document(session, tenant)
    item = await self.item(session, tenant, document_id)
    await session.execute(text("CREATE FUNCTION refuse_item() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'boom'; END $$"))
    await session.execute(text("CREATE TRIGGER refuse_item BEFORE DELETE ON invoice_inbox_items FOR EACH ROW EXECUTE FUNCTION refuse_item()"))
    result = await svc.delete_document(session, str(tenant.company_id), document_id)
    assert (result["ok"], result["discardedInboxItemIds"]) == (True, [item])
    assert await row(session, document_id) is None
    assert await self.exists(session, item) is True


# ── validated mime type persistence ─────────────────────────────────────────────────────────────────────────────────


class TestValidatedMimeTypePersistence:
  async def test_upload_document_stores_and_stamps_the_sniffed_type_not_the_declared_one(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket
  ) -> None:
    company, user = ids(tenant)
    doc = await svc.upload_document(session, user, company, {"name": "IMG_0001.heif", "buffer": iso_bmff("heic"), "type": "image/heif"})
    assert doc["mime_type"] == "image/heic"
    assert bucket.calls["upload"][0][2] == "image/heic"

  async def test_upload_document_sniffs_an_undeclared_type_instead_of_storing_null_for_a_real_pdf(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket
  ) -> None:
    company, user = ids(tenant)
    doc = await svc.upload_document(session, user, company, {"name": "kvitto.pdf", "buffer": pdf_buffer("undeclared")})
    assert doc["mime_type"] == "application/pdf"
    assert bucket.calls["upload"][0][2] == "application/pdf"

  async def test_complete_pending_document_upload_persists_the_sniffed_type(self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket) -> None:
    company, user = ids(tenant)
    bucket.objects[build_pending_document_storage_path(company, user, UPLOAD_ID, "IMG_0001.heif")] = StoredBlob(iso_bmff("heic"), "")
    completed = await svc.complete_pending_document_upload(session, company, user, UPLOAD_ID, "IMG_0001.heif", "image/heif")
    assert completed.document["mime_type"] == "image/heic"

  async def test_complete_pending_document_upload_retry_accepts_the_stored_family_member_for_the_declared_one(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket
  ) -> None:
    company, user = ids(tenant)
    bucket.objects[build_pending_document_storage_path(company, user, UPLOAD_ID, "IMG_0001.heif")] = StoredBlob(iso_bmff("heic"), "")
    first = await svc.complete_pending_document_upload(session, company, user, UPLOAD_ID, "IMG_0001.heif", "image/heif")
    uploads = len(bucket.calls["upload"])
    again = await svc.complete_pending_document_upload(session, company, user, UPLOAD_ID, "IMG_0001.heif", "image/heif")
    assert again.document == first.document
    assert len(bucket.calls["upload"]) == uploads

  async def test_complete_pending_document_upload_retry_reads_no_completed_row_whose_key_is_not_inside_the_company(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket
  ) -> None:
    company, user = ids(tenant)
    bucket.objects[build_pending_document_storage_path(company, user, UPLOAD_ID, "IMG_0001.heif")] = StoredBlob(iso_bmff("heic"), "")
    await svc.complete_pending_document_upload(session, company, user, UPLOAD_ID, "IMG_0001.heif", "image/heif")
    foreign = f"documents/{uuid4()}/{uuid4()}/IMG_0001.heif"
    bucket.objects[foreign] = StoredBlob(iso_bmff("heic"), "image/heic")
    async with session.begin_nested():
      await session.execute(text("ALTER TABLE document_attachments DISABLE TRIGGER USER"))
      await session.execute(text("UPDATE document_attachments SET storage_path = :p WHERE id = :id"), {"p": foreign, "id": UPLOAD_ID})
      await session.execute(text("ALTER TABLE document_attachments ENABLE TRIGGER USER"))
    bucket.calls.clear()
    with pytest.raises(RuntimeError, match="Failed to read completed document upload"):
      await svc.complete_pending_document_upload(session, company, user, UPLOAD_ID, "IMG_0001.heif", "image/heif")
    assert bucket.calls["download"] == []

  async def test_complete_pending_document_upload_retry_still_rejects_a_genuinely_different_stored_type(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket
  ) -> None:
    company, user = ids(tenant)
    bucket.objects[build_pending_document_storage_path(company, user, UPLOAD_ID, "IMG_0001.heif")] = StoredBlob(iso_bmff("heic"), "")
    await svc.complete_pending_document_upload(session, company, user, UPLOAD_ID, "IMG_0001.heif", "image/heif")
    async with session.begin_nested():
      await session.execute(text("ALTER TABLE document_attachments DISABLE TRIGGER USER"))
      await session.execute(text("UPDATE document_attachments SET mime_type = 'image/jpeg' WHERE id = :id"), {"id": UPLOAD_ID})
      await session.execute(text("ALTER TABLE document_attachments ENABLE TRIGGER USER"))
    with pytest.raises(RuntimeError, match="different file metadata"):
      await svc.complete_pending_document_upload(session, company, user, UPLOAD_ID, "IMG_0001.heif", "image/heif")

  async def test_create_new_version_passes_the_sniffed_type_to_the_versioning_rpc_and_the_storage_object(
    self, session: AsyncSession, tenant: Seeded, bucket: FakeBucket, documents_owner: PinReads, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    company, user = ids(tenant)
    original = str(await insert_document(session, tenant, None))
    seen: list[Any] = []
    real = documents.create_document_version

    async def spy(*args: Any) -> Any:
      seen.append(args)
      return await real(*args)

    monkeypatch.setattr(documents, "create_document_version", spy)
    await svc.create_new_version(session, user, company, original, {"name": "IMG_0002.heif", "buffer": iso_bmff("heic"), "type": "image/heif"})
    assert seen[0][6] == "image/heic"
    assert bucket.calls["upload"][0][2] == "image/heic"


# The upload-time check of DUPLICATE_MESSAGE keeps the fake's collision answer Supabase's.
assert DUPLICATE_MESSAGE == "The resource already exists"
