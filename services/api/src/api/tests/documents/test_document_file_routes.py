"""Ports of the tests of GET /documents/{id}/extraction-status (11), /inline (13) and /integrity (11), under
src/app/api/documents/[id]/.

The documents bucket (download) and bookkeeping's storage-proxy helpers are stubs until bookkeeping.api.12; the
cases replace them as the TS mocked the Supabase storage client, and give OPAQUE_DOCUMENT_CSP / inlineSafeMimeType
the TS's values while they are stubs. ensurePreview and decodeHeicToJpeg (documents.api.03) are replaced as the TS
mocked them.
"""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import httpx
import pytest
from api.bookkeeping import service as bookkeeping
from api.documents import preview as documents_preview
from api.documents.endpoints import ABANDONED_STAMP, resolve_content_type
from api.documents.extraction_status import derive_extraction_status
from api.documents.read import image as read_image
from api.tests.documents.conftest import anonymous, fake_while_stubbed, insert_doc, seed
from api.tests.fixtures.pg import Seeded
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

OPAQUE_CSP = "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data: blob:"
_INLINE_SAFE = {"application/pdf", "image/jpeg", "image/png", "image/webp", "image/gif", "image/heic", "image/heif"}


def _inline_safe(mime_type: str | None) -> str | None:
  if not mime_type:
    return None
  essence = mime_type.split(";")[0].strip().lower()
  return essence if essence in _INLINE_SAFE else None


@pytest.fixture(autouse=True)
def storage_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
  """storage-proxy.ts's OPAQUE_DOCUMENT_CSP and inlineSafeMimeType (bookkeeping.api.12), the TS values."""
  fake_while_stubbed(monkeypatch, bookkeeping, "opaque_document_csp", lambda: OPAQUE_CSP)
  fake_while_stubbed(monkeypatch, bookkeeping, "inline_safe_mime_type", _inline_safe)


class Bucket:
  def __init__(self) -> None:
    self.calls: list[str] = []
    self.answer = bookkeeping.StoredObject(data=b"%PDF-1.4")

  async def __call__(self, storage_path: str, company_id: Any = None) -> bookkeeping.StoredObject:
    self.calls.append(storage_path)
    return self.answer


@pytest.fixture
def bucket(monkeypatch: pytest.MonkeyPatch) -> Bucket:
  """downloadDocumentObject (storage-key.ts), whose storage download the TS mocked."""
  fake = Bucket()
  monkeypatch.setattr(bookkeeping, "download_document_object_of_company", fake)
  return fake


# ── extraction-status ───────────────────────────────────────────────────────────────────────────────────────────

BASE = {"extracted_at": "2026-08-20T10:00:00Z", "extracted_data": None, "extraction_model": None}


class TestDeriveExtractionStatus:
  async def test_is_running_while_unstamped_on_a_configured_deployment(self) -> None:
    assert derive_extraction_status({**BASE, "extracted_at": None}, True) == "running"

  async def test_is_disabled_while_unstamped_on_an_unconfigured_deployment(self) -> None:
    assert derive_extraction_status({**BASE, "extracted_at": None}, False) == "disabled"

  async def test_is_succeeded_when_data_landed(self) -> None:
    assert derive_extraction_status({**BASE, "extracted_data": {"a": 1}}, True) == "succeeded"

  async def test_maps_the_quiet_skips_to_disabled(self) -> None:
    for model in ("skipped:no_ai_entitlement", "skipped:ai_unconfigured", "skipped:sandbox", "skipped:client_opt_out", "skipped:system_generated"):
      assert derive_extraction_status({**BASE, "extraction_model": model}, True) == "disabled"

  async def test_maps_every_other_skip_to_unsupported_and_failures_to_failed(self) -> None:
    assert derive_extraction_status({**BASE, "extraction_model": "skipped:unsupported_mime"}, True) == "unsupported"
    assert derive_extraction_status({**BASE, "extraction_model": "skipped:ai_no_vision"}, True) == "unsupported"
    assert derive_extraction_status({**BASE, "extraction_model": "failed:no_raw_text"}, True) == "failed"
    assert derive_extraction_status({**BASE, "extraction_model": None}, True) == "failed"


class _AiStatus:
  def __init__(self, configured: bool) -> None:
    self.configured = configured


@pytest.fixture
def ai_configured(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
  from api.documents import endpoints

  state = [True]
  monkeypatch.setattr(endpoints, "get_ai_status", lambda: _AiStatus(state[0]))
  return state


class TestExtractionStatusRoute:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, tenant: Seeded) -> None:
    assert (await anonymous(app, "GET", f"/documents/{uuid4()}/extraction-status")).status_code == 401

  async def test_returns_404_for_an_unknown_document(self, client: httpx.AsyncClient, tenant: Seeded, ai_configured: list[bool]) -> None:
    assert (await client.get(f"/documents/{uuid4()}/extraction-status")).status_code == 404

  async def test_returns_the_derived_status(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, ai_configured: list[bool]) -> None:
    doc = await insert_doc(session, tenant, extracted_at="2026-08-20T10:00:00Z", extraction_model="skipped:no_ai_entitlement")
    res = await client.get(f"/documents/{doc}/extraction-status")
    assert (res.status_code, res.json()["data"]["status"]) == (200, "disabled")

  async def test_answers_disabled_immediately_on_an_unconfigured_deployment(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, ai_configured: list[bool]
  ) -> None:
    ai_configured[0] = False
    doc = await insert_doc(session, tenant)
    assert (await client.get(f"/documents/{doc}/extraction-status")).json()["data"]["status"] == "disabled"

  @pytest.mark.needs_stub("api.transactions.service.read_underlag_facts")
  async def test_returns_the_documents_facts_once_it_is_read_so_a_review_can_book_its_moms(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, ai_configured: list[bool]
  ) -> None:
    doc = await insert_doc(
      session,
      tenant,
      extracted_at="2026-09-26T19:00:00Z",
      extracted_data={"totals": {"vatAmount": 200, "total": 1000}, "vatBreakdown": [{"rate": 25, "base": 800, "amount": 200}]},
      extraction_model="claude",
    )
    data = (await client.get(f"/documents/{doc}/extraction-status")).json()["data"]
    assert data["status"] == "succeeded"
    assert (data["facts"]["vat_amount"], data["facts"]["vat_rate"]) == (200, 25)

  async def test_returns_no_facts_while_the_extraction_is_still_running(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, ai_configured: list[bool]
  ) -> None:
    doc = await insert_doc(session, tenant)
    data = (await client.get(f"/documents/{doc}/extraction-status")).json()["data"]
    assert (data["status"], data["facts"]) == ("running", None)


# The reading runs after the upload answered. When the run reading it is frozen or killed, nothing ever stamps the
# document, and the route answered "running" on every later visit.


class Extensions:
  def __init__(self) -> None:
    self.asked: list[str] = []
    self.installed = True

  def get(self, extension_id: str) -> Any:
    self.asked.append(extension_id)
    return {"id": extension_id} if self.installed else None


@pytest.fixture
def extensions(monkeypatch: pytest.MonkeyPatch) -> Extensions:
  from api.documents import endpoints

  fake = Extensions()
  monkeypatch.setattr(endpoints, "extension_registry", fake)
  return fake


class Stamps:
  def __init__(self) -> None:
    self.calls = 0
    self.before: Any = None

  def wrap(self, original: Any) -> Any:
    async def stamp(session: AsyncSession, *args: Any) -> Any:
      self.calls += 1
      if self.before is not None:
        await self.before(session)
      return await original(session, *args)

    return stamp


@pytest.fixture
def stamps(monkeypatch: pytest.MonkeyPatch) -> Stamps:
  from api.documents import repository

  fake = Stamps()
  monkeypatch.setattr(repository, "stamp_abandoned_reading", fake.wrap(repository.stamp_abandoned_reading))
  return fake


def minutes_ago(n: float) -> str:
  return (datetime.now(UTC) - timedelta(minutes=n)).isoformat()


def levels(logs: list[dict[str, Any]], level: str) -> list[dict[str, Any]]:
  return [entry for entry in logs if entry["log_level"] == level and "abandoned" in entry["event"]]


async def unstamped(session: AsyncSession, tenant: Seeded, created_minutes_ago: float) -> Any:
  return await insert_doc(session, tenant, created_at=minutes_ago(created_minutes_ago))


async def stamp_of(session: AsyncSession, doc: Any) -> tuple[Any, Any]:
  found = (await session.execute(text("SELECT extracted_at, extraction_model FROM document_attachments WHERE id = :d"), {"d": doc})).one()
  return found.extracted_at, found.extraction_model


class TestAbandonedReading:
  async def test_answers_failed_for_a_reading_still_open_ten_minutes_after_the_upload_stamps_it_and_reports_it_once(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, ai_configured: list[bool], extensions: Extensions, stamps: Stamps
  ) -> None:
    doc = await unstamped(session, tenant, 11)
    with capture_logs() as logs:
      res = await client.get(f"/documents/{doc}/extraction-status")
    data = res.json()["data"]
    assert (res.status_code, data["status"], data["extraction_model"]) == (200, "failed", ABANDONED_STAMP)
    assert data["extracted_at"] is not None
    extracted_at, model = await stamp_of(session, doc)
    assert extracted_at is not None and model == "failed:abandoned"
    errors = [entry for entry in logs if entry["log_level"] == "error" and "interrupted" in entry["event"]]
    assert len(errors) == 1
    assert (errors[0]["doc"], errors[0]["companyId"]) == (str(doc), str(tenant.company_id))

  async def test_answers_from_the_row_as_it_is_now_when_the_stamp_matched_nothing(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, ai_configured: list[bool], extensions: Extensions, stamps: Stamps
  ) -> None:
    """The reading landed between the read and the write: "failed" is final for the screen that polls, and it would
    never have shown the reading that did arrive."""
    doc = await unstamped(session, tenant, 11)

    async def reading_lands(s: AsyncSession) -> None:
      await s.execute(
        text("UPDATE document_attachments SET extracted_at = now(), extracted_data = CAST(:x AS jsonb), extraction_model = 'claude' WHERE id = :d"),
        {"x": '{"totals": {"vatAmount": 200, "total": 1000}, "vatBreakdown": [{"rate": 25, "base": 800, "amount": 200}]}', "d": doc},
      )

    stamps.before = reading_lands
    with capture_logs() as logs:
      data = (await client.get(f"/documents/{doc}/extraction-status")).json()["data"]
    assert (data["status"], data["extraction_model"]) == ("succeeded", "claude")
    assert levels(logs, "error") == []

  async def test_does_not_report_again_when_another_poll_stamped_it_first(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, ai_configured: list[bool], extensions: Extensions, stamps: Stamps
  ) -> None:
    doc = await unstamped(session, tenant, 11)

    async def other_poll(s: AsyncSession) -> None:
      await s.execute(text("UPDATE document_attachments SET extracted_at = now(), extraction_model = 'failed:abandoned' WHERE id = :d"), {"d": doc})

    stamps.before = other_poll
    with capture_logs() as logs:
      data = (await client.get(f"/documents/{doc}/extraction-status")).json()["data"]
    assert (data["status"], data["extraction_model"]) == ("failed", ABANDONED_STAMP)
    assert levels(logs, "error") == []

  async def test_still_answers_failed_when_the_stamp_is_refused_with_a_warning(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, ai_configured: list[bool], extensions: Extensions, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """A document on a locked period: the database refuses the stamp."""
    from api.documents import repository

    async def refused(*_args: Any) -> repository.Fetched:
      return repository.Fetched(rows=[], error={"message": "locked/closed fiscal period"})

    monkeypatch.setattr(repository, "stamp_abandoned_reading", refused)
    doc = await unstamped(session, tenant, 11)
    with capture_logs() as logs:
      assert (await client.get(f"/documents/{doc}/extraction-status")).json()["data"]["status"] == "failed"
    assert levels(logs, "error") == []
    assert len(levels(logs, "warning")) == 1

  async def test_leaves_a_reading_alone_while_it_can_still_be_running(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, ai_configured: list[bool], extensions: Extensions, stamps: Stamps
  ) -> None:
    doc = await unstamped(session, tenant, 9)
    assert (await client.get(f"/documents/{doc}/extraction-status")).json()["data"]["status"] == "running"
    assert stamps.calls == 0
    assert await stamp_of(session, doc) == (None, None)

  async def test_settles_an_old_row_that_never_got_a_stamp_without_an_alert_nobody_can_act_on(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, ai_configured: list[bool], extensions: Extensions, stamps: Stamps
  ) -> None:
    doc = await unstamped(session, tenant, 3 * 24 * 60)
    with capture_logs() as logs:
      assert (await client.get(f"/documents/{doc}/extraction-status")).json()["data"]["status"] == "failed"
    assert levels(logs, "error") == []
    assert len(levels(logs, "info")) == 1

  async def test_answers_disabled_and_stamps_nothing_where_no_extension_reads_uploads_at_all(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, ai_configured: list[bool], extensions: Extensions, stamps: Stamps
  ) -> None:
    extensions.installed = False
    doc = await unstamped(session, tenant, 11)
    assert (await client.get(f"/documents/{doc}/extraction-status")).json()["data"]["status"] == "disabled"
    assert extensions.asked == ["document-extraction"]
    assert stamps.calls == 0
    assert await stamp_of(session, doc) == (None, None)

  async def test_never_touches_a_document_that_has_its_stamp_however_old(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, ai_configured: list[bool], extensions: Extensions, stamps: Stamps
  ) -> None:
    doc = await insert_doc(session, tenant, created_at=minutes_ago(600), extracted_at=minutes_ago(599), extraction_model="failed:no_raw_text")
    assert (await client.get(f"/documents/{doc}/extraction-status")).json()["data"]["status"] == "failed"
    assert stamps.calls == 0

  async def test_is_404_for_an_id_that_is_not_a_uuid(self, client: httpx.AsyncClient, tenant: Seeded, ai_configured: list[bool]) -> None:
    res = await client.get("/documents/new/extraction-status")
    assert (res.status_code, res.json()["error"]["code"]) == (404, "DOC_NOT_FOUND")


# ── inline ──────────────────────────────────────────────────────────────────────────────────────────────────────

NFD_FILE_NAME = "kvitto förvaring.pdf"


class Previews:
  def __init__(self) -> None:
    self.calls: list[dict[str, Any]] = []
    self.answer: bytes | None = None

  async def __call__(self, bucket: Any, doc: dict[str, Any]) -> bytes | None:
    self.calls.append(doc)
    return self.answer


class Decoder:
  def __init__(self) -> None:
    self.calls = 0
    self.answer: bytes | Exception = b"JPEGDATA"

  async def __call__(self, data: bytes) -> bytes:
    self.calls += 1
    if isinstance(self.answer, Exception):
      raise self.answer
    return self.answer


@pytest.fixture
def previews(monkeypatch: pytest.MonkeyPatch) -> Previews:
  fake = Previews()
  monkeypatch.setattr(documents_preview, "ensure_preview", fake)
  return fake


@pytest.fixture
def decoder(monkeypatch: pytest.MonkeyPatch) -> Decoder:
  fake = Decoder()
  monkeypatch.setattr(read_image, "decode_heic_to_jpeg", fake)
  return fake


async def inline_doc(session: AsyncSession, tenant: Seeded, **columns: Any) -> Any:
  return await insert_doc(
    session, tenant, **{"file_name": NFD_FILE_NAME, "mime_type": "application/pdf", "storage_path": "documents/user-1/doc-1.pdf", **columns}
  )


class TestInline:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, tenant: Seeded) -> None:
    assert (await anonymous(app, "GET", f"/documents/{uuid4()}/inline")).status_code == 401

  async def test_returns_404_when_the_document_is_not_found(self, client: httpx.AsyncClient, tenant: Seeded, bucket: Bucket) -> None:
    res = await client.get("/documents/doc-1/inline")
    assert (res.status_code, res.json()["error"]) == (404, "Document not found")

  async def test_returns_404_when_the_document_is_outside_the_active_company(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, bucket: Bucket
  ) -> None:
    foreign = await inline_doc(session, await seed(session, name="Annat AB"))
    assert (await client.get(f"/documents/{foreign}/inline")).status_code == 404
    assert bucket.calls == []

  async def test_returns_404_and_reads_nothing_for_a_row_whose_key_is_not_inside_the_company(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, bucket: Bucket, previews: Previews
  ) -> None:
    doc = await inline_doc(session, tenant, storage_path=f"documents/{uuid4()}/user-9/1767000000000_faktura.pdf")
    res = await client.get(f"/documents/{doc}/inline")
    assert (res.status_code, res.json()["error"]) == (404, "Document not found")
    assert bucket.calls == []
    assert previews.calls == []

  async def test_returns_500_when_the_storage_download_fails(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, bucket: Bucket) -> None:
    doc = await inline_doc(session, tenant)
    bucket.answer = bookkeeping.StoredObject(data=None, error="boom")
    res = await client.get(f"/documents/{doc}/inline")
    assert res.status_code == 500
    # getUserErrorMessage always answers a sentence (its generic Swedish one here), never undefined.
    assert res.json() == {"error": "Failed to download document: Något gick fel. Försök igen, och kontakta support om det fortsätter."}
    bucket.answer = bookkeeping.StoredObject(data=None, error=None)
    assert (await client.get(f"/documents/{doc}/inline")).json() == {
      "error": "Failed to download document: Något gick fel. Försök igen, och kontakta support om det fortsätter."
    }

  async def test_streams_the_file_with_an_rfc_5987_content_disposition_for_an_nfd_filename(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, bucket: Bucket
  ) -> None:
    doc = await inline_doc(session, tenant)
    res = await client.get(f"/documents/{doc}/inline")
    assert res.status_code == 200
    disposition = res.headers["content-disposition"]
    assert "inline" in disposition
    assert "filename*=UTF-8''kvitto%20f%C3%B6rvaring.pdf" in disposition
    assert 'filename="kvitto f_rvaring.pdf"' in disposition
    assert res.headers["content-type"] == "application/pdf"
    assert res.headers["cache-control"] == "private, no-store"
    assert "content-security-policy" not in res.headers

  async def test_serves_a_photo_its_kept_preview_small_and_cacheable_and_the_file_itself_on_original(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, bucket: Bucket, previews: Previews
  ) -> None:
    heic = await inline_doc(session, tenant, file_name="IMG_7484.heic", mime_type="image/heic", file_size_bytes=2_500_000)
    previews.answer = b"PREVIEW"
    res = await client.get(f"/documents/{heic}/inline")
    assert res.status_code == 200
    assert res.headers["content-type"] == "image/jpeg"
    assert 'filename="IMG_7484.jpg"' in res.headers["content-disposition"]
    assert res.headers["cache-control"] == "private, max-age=3600"
    assert res.headers["x-preview"] == "v1"
    assert res.content == b"PREVIEW"
    assert previews.calls == [{"id": str(heic), "company_id": str(tenant.company_id), "mime": "image/heic", "storage_path": "documents/user-1/doc-1.pdf"}]
    assert bucket.calls == []

    large = await inline_doc(session, tenant, file_name="kvitto.jpg", mime_type="image/jpeg", file_size_bytes=4_900_000)
    await client.get(f"/documents/{large}/inline")
    assert len(previews.calls) == 2
    small = await inline_doc(session, tenant, file_name="liten.jpg", mime_type="image/jpeg", file_size_bytes=80_000)
    await client.get(f"/documents/{small}/inline")
    assert len(previews.calls) == 2

    bucket.answer = bookkeeping.StoredObject(data=b"ORIGINAL")
    original = await client.get(f"/documents/{large}/inline?original=1")
    assert original.content == b"ORIGINAL"
    assert len(previews.calls) == 2

  async def test_serves_an_iphone_heic_photo_decoded_to_jpeg_and_the_original_when_the_decoder_gives_up(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, bucket: Bucket, previews: Previews, decoder: Decoder
  ) -> None:
    doc = await inline_doc(session, tenant, file_name="IMG_7484.heic", mime_type="image/heic")
    bucket.answer = bookkeeping.StoredObject(data=bytes([0x00, 0x00, 0x00, 0x18]))
    res = await client.get(f"/documents/{doc}/inline")
    assert res.status_code == 200
    assert res.headers["content-type"] == "image/jpeg"
    assert 'filename="IMG_7484.jpg"' in res.headers["content-disposition"]
    assert "content-security-policy" not in res.headers
    assert res.content == b"JPEGDATA"
    assert decoder.calls == 1

    legacy = await inline_doc(session, tenant, file_name="IMG_7485.HEIC", mime_type=None)
    decoder.answer = RuntimeError("not a HEIF")
    fallback = await client.get(f"/documents/{legacy}/inline")
    assert fallback.status_code == 200
    assert fallback.headers["content-type"] == "image/heic"
    assert 'filename="IMG_7485.HEIC"' in fallback.headers["content-disposition"]

  async def test_serves_raster_images_without_the_sandboxing_csp(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, bucket: Bucket
  ) -> None:
    doc = await inline_doc(session, tenant, file_name="kvitto.png", mime_type="image/png")
    bucket.answer = bookkeeping.StoredObject(data=bytes([0x89, 0x50, 0x4E, 0x47]))
    res = await client.get(f"/documents/{doc}/inline")
    assert (res.status_code, res.headers["content-type"]) == (200, "image/png")
    assert "content-security-policy" not in res.headers

  async def test_previews_the_detected_type_while_retaining_a_mismatched_original_filename(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, bucket: Bucket
  ) -> None:
    jpeg = bytes([0xFF, 0xD8, 0xFF, 0xE0]) + b"\x00\x10JFIF" + bytes(64)
    doc = await inline_doc(session, tenant, file_name="receipt.png", mime_type="image/jpeg")
    bucket.answer = bookkeeping.StoredObject(data=jpeg)
    res = await client.get(f"/documents/{doc}/inline")
    assert (res.status_code, res.headers["content-type"]) == (200, "image/jpeg")
    assert 'filename="receipt.png"' in res.headers["content-disposition"]
    assert res.headers["x-content-type-options"] == "nosniff"
    assert res.content == jpeg

  async def test_serves_html_documents_with_a_sandboxing_csp_that_blocks_outbound_requests(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, bucket: Bucket
  ) -> None:
    doc = await inline_doc(session, tenant, file_name="faktura.html", mime_type="text/html")
    bucket.answer = bookkeeping.StoredObject(data=b'<img src="https://tracker.example/pixel.gif">')
    res = await client.get(f"/documents/{doc}/inline")
    assert (res.status_code, res.headers["content-type"]) == (200, "text/html")
    assert res.headers["content-security-policy"] == OPAQUE_CSP
    assert res.headers["x-content-type-options"] == "nosniff"

  @pytest.mark.parametrize(
    ("mime_type", "file_name", "body"),
    [
      ("application/xml", "peppol-faktura.xml", '<?xml version="1.0"?><Invoice/>'),
      ("text/xml", "peppol-faktura.xml", '<?xml version="1.0"?><Invoice/>'),
      ("application/xhtml+xml", "arsredovisning.xhtml", '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><script>alert(1)</script></html>'),
      ("image/svg+xml", "logga.svg", '<svg xmlns="http://www.w3.org/2000/svg"><script>alert(document.cookie)</script></svg>'),
      ("application/json", "psd2-svar.json", '{"transactions":[]}'),
    ],
  )
  async def test_serves_inline_but_under_the_sandboxing_csp(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, bucket: Bucket, mime_type: str, file_name: str, body: str
  ) -> None:
    doc = await inline_doc(session, tenant, file_name=file_name, mime_type=mime_type)
    bucket.answer = bookkeeping.StoredObject(data=body.encode())
    res = await client.get(f"/documents/{doc}/inline")
    assert (res.status_code, res.headers["content-type"].split(";")[0]) == (200, mime_type)
    assert "inline" in res.headers["content-disposition"]
    assert res.headers["content-security-policy"] == OPAQUE_CSP
    assert res.headers["x-content-type-options"] == "nosniff"

  async def test_sandboxes_a_legacy_row_whose_type_is_spoofed_with_casing_or_parameters(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, bucket: Bucket
  ) -> None:
    doc = await inline_doc(session, tenant, file_name="faktura.html", mime_type="TEXT/HTML; charset=utf-8")
    res = await client.get(f"/documents/{doc}/inline")
    assert (res.status_code, res.headers["content-security-policy"]) == (200, OPAQUE_CSP)

  async def test_sandboxes_an_unknown_type_the_extension_fallback_cannot_resolve(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, bucket: Bucket
  ) -> None:
    doc = await inline_doc(session, tenant, file_name="underlag.bin", mime_type=None)
    res = await client.get(f"/documents/{doc}/inline")
    assert (res.status_code, res.headers["content-type"], res.headers["content-security-policy"]) == (200, "application/octet-stream", OPAQUE_CSP)

  async def test_keeps_the_extension_fallback_for_legacy_pdf_rows_without_adding_the_csp(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, bucket: Bucket
  ) -> None:
    doc = await inline_doc(session, tenant, file_name="kvitto.pdf", mime_type=None)
    res = await client.get(f"/documents/{doc}/inline")
    assert (res.status_code, res.headers["content-type"]) == (200, "application/pdf")
    assert "content-security-policy" not in res.headers
    assert resolve_content_type("kvitto.pdf", "application/octet-stream") == "application/pdf"
    # `?? dbMimeType ?? 'application/octet-stream'`: an empty stored type is kept, only a missing one falls through.
    assert resolve_content_type("kvitto.zzz", "") == ""
    assert resolve_content_type("kvitto.zzz", None) == "application/octet-stream"


# ── integrity ───────────────────────────────────────────────────────────────────────────────────────────────────


class Magic:
  def __init__(self) -> None:
    self.calls: list[tuple[bytes, str]] = []
    self.answer: str | None = None

  def __call__(self, header: bytes, mime_type: str) -> str | None:
    self.calls.append((header, mime_type))
    return self.answer


@pytest.fixture
def magic(monkeypatch: pytest.MonkeyPatch) -> Magic:
  fake = Magic()
  monkeypatch.setattr(bookkeeping, "validate_document_magic_bytes", fake)
  return fake


class TestIntegrity:
  async def test_returns_401_when_the_user_is_not_authenticated(self, app: FastAPI, tenant: Seeded, bucket: Bucket) -> None:
    assert (await anonymous(app, "GET", f"/documents/{uuid4()}/integrity")).status_code == 401
    assert bucket.calls == []

  async def test_resolves_the_session_through_the_route_context(self, client: httpx.AsyncClient, tenant: Seeded, bucket: Bucket) -> None:
    # Accounted pinned requireAuth over a hand-rolled getUser(); here the route context is the only door.
    assert (await client.get(f"/documents/{uuid4()}/integrity")).status_code == 404

  async def test_returns_400_when_id_is_not_a_uuid(self, client: httpx.AsyncClient, tenant: Seeded) -> None:
    res = await client.get("/documents/not-a-uuid/integrity")
    assert res.status_code == 400
    assert "invalid" in res.json()["error"].lower()

  async def test_returns_404_when_document_is_not_found_or_is_superseded(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, bucket: Bucket
  ) -> None:
    assert (await client.get(f"/documents/{uuid4()}/integrity")).status_code == 404
    superseded = await insert_doc(session, tenant, is_current_version=False)
    assert (await client.get(f"/documents/{superseded}/integrity")).status_code == 404
    assert bucket.calls == []

  async def test_returns_404_when_caller_is_not_a_member_of_the_document_company(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, bucket: Bucket
  ) -> None:
    foreign = await insert_doc(session, await seed(session, name="Annat AB"))
    res = await client.get(f"/documents/{foreign}/integrity")
    assert (res.status_code, res.json()["error"]) == (404, "Document not found")
    assert bucket.calls == []

  async def test_returns_404_and_reads_nothing_for_a_document_whose_key_is_not_inside_its_company(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, bucket: Bucket
  ) -> None:
    doc = await insert_doc(session, tenant, mime_type="application/pdf", storage_path=f"documents/{uuid4()}/user-9/bar.pdf")
    res = await client.get(f"/documents/{doc}/integrity")
    assert (res.status_code, res.json()["error"]) == (404, "Document not found")
    assert bucket.calls == []

  async def test_probes_a_document_in_another_company_the_caller_belongs_to(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, bucket: Bucket, magic: Magic
  ) -> None:
    other = await seed(session, name="Annat AB")
    await session.execute(
      text("INSERT INTO company_members (company_id, user_id, role) VALUES (:c, :u, 'member')"), {"c": other.company_id, "u": tenant.user_id}
    )
    doc = await insert_doc(session, other)
    res = await client.get(f"/documents/{doc}/integrity")
    assert (res.status_code, res.json()) == (200, {"data": {"valid": True}})

  async def test_returns_valid_true_and_skips_download_when_mime_type_is_null(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, bucket: Bucket
  ) -> None:
    doc = await insert_doc(session, tenant, mime_type=None)
    res = await client.get(f"/documents/{doc}/integrity")
    assert (res.status_code, res.json()["data"]["valid"]) == (200, True)
    assert bucket.calls == []

  async def test_returns_valid_true_when_the_bytes_match_the_declared_mime_type(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, bucket: Bucket, magic: Magic
  ) -> None:
    doc = await insert_doc(session, tenant, mime_type="application/pdf", storage_path="documents/foo/bar.pdf")
    bucket.answer = bookkeeping.StoredObject(data=b"%PDF-1.7\n" + bytes(100))
    res = await client.get(f"/documents/{doc}/integrity")
    assert res.status_code == 200
    assert res.json()["data"] == {"valid": True}
    # Only the first 16 bytes reach the magic-byte check.
    assert magic.calls == [((b"%PDF-1.7\n" + bytes(100))[:16], "application/pdf")]

  async def test_returns_valid_false_without_leaking_the_reason_text(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, bucket: Bucket, magic: Magic
  ) -> None:
    doc = await insert_doc(session, tenant, mime_type="application/pdf")
    bucket.answer = bookkeeping.StoredObject(data=bytes(4))
    magic.answer = "Internal /storage/v1/object error 42"
    res = await client.get(f"/documents/{doc}/integrity")
    assert (res.status_code, res.json()) == (200, {"data": {"valid": False}})
    assert "storage/v1/object" not in res.text

  async def test_returns_a_generic_500_without_leaking_the_underlying_storage_error(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, bucket: Bucket
  ) -> None:
    doc = await insert_doc(session, tenant, mime_type="application/pdf")
    bucket.answer = bookkeeping.StoredObject(data=None, error="storage internal: bucket=documents object=secret/path.pdf")
    res = await client.get(f"/documents/{doc}/integrity")
    assert (res.status_code, res.json()) == (500, {"error": "Integrity check unavailable"})
    assert "secret/path.pdf" not in res.text

  async def test_authorizes_on_the_membership_before_the_download(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, bucket: Bucket
  ) -> None:
    # The TS pinned (in its source) that the membership read runs before the service-role download.
    foreign = await insert_doc(session, await seed(session, name="Annat AB"))
    await client.get(f"/documents/{foreign}/integrity")
    assert bucket.calls == []
