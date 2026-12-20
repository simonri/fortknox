"""Ports of src/lib/documents/read/__tests__: store (32), store-lanes (7, one of them a table), on-demand (4) and search
(3).

The TS cases ran the store over a Supabase double that answered the backfill selects from a script and recorded the
writes. Here the documents are rows in the migrated database, the candidate functions are the ported RPCs, and the
writes are read back. The router (readDocumentBytes), the download and the kept preview are stood in for as the TS
mocked them; arkiv's meter is `arkiv_fake.usage` (conftest).
"""

import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from api.ai.call_limit import AiCallTimeoutError, with_ai_deadline
from api.bookkeeping import service as bookkeeping
from api.documents import repository
from api.documents import service as documents_service
from api.documents.read import lanes, on_demand, pdf, router, search, store, vision
from api.documents.read.lanes import ReadPlan
from api.documents.read.types import READ_GAVE_UP, ReaderUnavailableError, ReadOk, ReadOptions, ReadPage, ReadSkipped, WordBox
from api.settings import settings
from api.tests.documents.conftest import ArkivFake, insert_doc, insert_page, row, rows
from api.tests.fixtures.pg import Seeded, insert_posted_journal_entry
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 9, 17, 12, 0, tzinfo=UTC)


def days_ago(n: int) -> str:
  return (NOW - timedelta(days=n)).isoformat()


@dataclass(frozen=True)
class _Status:
  configured: bool


@dataclass
class Reading:
  """The router, the download and the kept preview, as the TS tests mocked them."""

  outcome: Any = None
  raises: BaseException | None = None
  preview: bytes | None = None
  download_error: str | None = None
  calls: list[tuple[bytes, str | None, ReadOptions]] = field(default_factory=list)
  downloads: list[str] = field(default_factory=list)


@pytest.fixture
def reading(monkeypatch: pytest.MonkeyPatch) -> Reading:
  r = Reading()

  async def read_document_bytes(data: bytes, mime: str | None, opts: ReadOptions | None = None) -> Any:
    r.calls.append((data, mime, opts or ReadOptions()))
    if r.raises is not None:
      raise r.raises
    return r.outcome

  async def download_document_object(storage_path: str, _company_id: Any) -> bookkeeping.StoredObject:
    r.downloads.append(storage_path)
    if r.download_error is not None:
      return bookkeeping.StoredObject(data=None, error=r.download_error)
    return bookkeeping.StoredObject(data=b"%PDF-", resolved_path=storage_path)

  async def kept_preview(_bucket: Any, _doc: dict[str, Any]) -> bytes | None:
    return r.preview

  monkeypatch.setattr(router, "read_document_bytes", read_document_bytes)
  # The TS mocked the download (the bucket holds no objects for these rows).
  monkeypatch.setattr(bookkeeping, "download_document_object", download_document_object)
  monkeypatch.setattr(store, "kept_preview", kept_preview)
  monkeypatch.setattr(store, "get_ai_status", lambda: _Status(True))
  return r


@dataclass
class Log:
  """The store's logger, as the TS test mocked createLogger: (level, message, fields)."""

  records: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)

  def _note(self, level: str, message: str, *args: Any) -> None:
    self.records.append((level, message, args[0] if args else {}))

  def info(self, message: str, *args: Any) -> None:
    self._note("info", message, *args)

  def warn(self, message: str, *args: Any) -> None:
    self._note("warn", message, *args)

  def error(self, message: str, *args: Any) -> None:
    self._note("error", message, *args)

  def at(self, level: str) -> list[tuple[str, dict[str, Any]]]:
    return [(m, f) for lvl, m, f in self.records if lvl == level]


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> Log:
  spy = Log()
  monkeypatch.setattr(store, "log", spy)
  return spy


def no_answer() -> Exception:
  """The Bedrock SDK error as it reaches the store: the message and a numeric status."""
  err = RuntimeError("Bedrock is unable to process your request.")
  err.status = 503  # type: ignore[attr-defined]
  return err


def page(page_no: int, reader: str = "pdf_text", page_text: str = "t", **over: Any) -> ReadPage:
  return ReadPage(page_no=page_no, text=page_text, reader=reader, has_text_layer=reader == "pdf_text", **over)  # type: ignore[arg-type]


def read_ok(*pages: tuple[int, str]) -> ReadOk:
  return ReadOk(pages=[page(n, r) for n, r in pages], reader=pages[0][1] if pages else "pdf_text", page_count=len(pages))  # type: ignore[arg-type]


async def doc_row(session: AsyncSession, document_id: UUID) -> dict[str, Any]:
  found = await row(session, "SELECT * FROM document_attachments WHERE id = :d", d=document_id)
  assert found is not None
  return found


async def readable(session: AsyncSession, document_id: UUID) -> dict[str, Any]:
  found = await row(session, f"SELECT {store.READABLE_COLUMNS} FROM document_attachments WHERE id = :d", d=document_id)
  assert found is not None
  return repository.readable_row(found)


async def stored_pages(session: AsyncSession, document_id: UUID) -> list[dict[str, Any]]:
  return await rows(session, "SELECT * FROM document_pages WHERE document_id = :d ORDER BY page_no", d=document_id)


# ── store.test.ts: readAndStoreDocument ─────────────────────────────────────────────────────────────────────────


class TestReadAndStoreDocument:
  async def test_replaces_the_pages_and_stamps_the_document_with_the_page_count(self, session: AsyncSession, seeded: Seeded, reading: Reading) -> None:
    doc = await insert_doc(session, seeded)
    await insert_page(session, seeded, doc, 7, "gammal sida")
    reading.outcome = ReadOk(
      reader="pdf_text",
      page_count=2,
      pages=[page(1, "pdf_text", "a", words=[WordBox(t="a", x0=1, y0=2, x1=3, y1=4)]), page(2, "claude_vision", "b")],
    )
    out = await store.read_and_store_document(session, await readable(session, doc))
    assert out == {"status": "read", "pages": 2, "reader": "pdf_text"}
    pages = await stored_pages(session, doc)
    assert [(p["page_no"], p["reader"], p["has_text_layer"], str(p["company_id"])) for p in pages] == [
      (1, "pdf_text", True, str(seeded.company_id)),
      (2, "claude_vision", False, str(seeded.company_id)),
    ]
    assert pages[0]["words"] == [{"t": "a", "x0": 1, "y0": 2, "x1": 3, "y1": 4}]
    assert pages[1]["words"] is None
    stamped = await doc_row(session, doc)
    assert (stamped["page_count"], stamped["read_error"]) == (2, None)
    assert stamped["pages_read_at"] is not None

  async def test_stamps_structured_and_unsupported_files_without_downloading(self, session: AsyncSession, seeded: Seeded, reading: Reading) -> None:
    structured = await insert_doc(session, seeded, mime_type="application/json")
    unsupported = await insert_doc(session, seeded, mime_type="application/octet-stream")
    assert await store.read_and_store_document(session, await readable(session, structured)) == {"status": "skipped", "reason": "structured"}
    assert await store.read_and_store_document(session, await readable(session, unsupported)) == {"status": "skipped", "reason": "unsupported_mime"}
    assert reading.downloads == []
    first = await doc_row(session, structured)
    assert (first["read_error"], first["page_count"]) == ("structured", None)
    assert first["pages_read_at"] is not None
    assert (await doc_row(session, unsupported))["read_error"] == "unsupported_mime"

  async def test_stamps_ai_unconfigured_so_the_backfill_retry_pass_can_find_the_row_later(
    self, session: AsyncSession, seeded: Seeded, reading: Reading
  ) -> None:
    doc = await insert_doc(session, seeded, mime_type="image/jpeg")
    reading.outcome = ReadSkipped(skipped="ai_unconfigured")
    assert await store.read_and_store_document(session, await readable(session, doc)) == {"status": "skipped", "reason": "ai_unconfigured"}
    stamped = await doc_row(session, doc)
    assert (stamped["read_error"], stamped["page_count"]) == ("ai_unconfigured", 0)

  async def test_lets_the_model_at_a_document_of_any_company_the_shelf_is_on_for_everyone(
    self, session: AsyncSession, seeded: Seeded, reading: Reading
  ) -> None:
    doc = await insert_doc(session, seeded)
    reading.outcome = ReadOk(reader="pdf_text", page_count=2, partial="ai_gated", pages=[page(1)])
    out = await store.read_and_store_document(session, await readable(session, doc))
    assert reading.calls == [(b"%PDF-", "application/pdf", ReadOptions(allow_model=True, max_model_pages=None))]
    assert out == {"status": "read", "pages": 1, "reader": "pdf_text", "partial": "partial:ai_gated"}
    stamped = await doc_row(session, doc)
    assert (stamped["read_error"], stamped["page_count"]) == ("partial:ai_gated", 2)

  async def test_records_a_download_failure_as_a_read_error_and_stamps_the_row(self, session: AsyncSession, seeded: Seeded, reading: Reading) -> None:
    doc = await insert_doc(session, seeded)
    reading.download_error = "Object not found"
    out = await store.read_and_store_document(session, await readable(session, doc))
    assert out == {"status": "error", "reason": "download_failed: Object not found"}
    assert (await doc_row(session, doc))["read_error"] == "download_failed: Object not found"

  async def test_reports_a_download_failure_once_it_was_stamped_without_a_word_and_nobody_knew_the_document_had_no_text(
    self, session: AsyncSession, seeded: Seeded, reading: Reading, log: Log
  ) -> None:
    doc = await insert_doc(session, seeded)
    reading.download_error = "Object not found"
    await store.read_and_store_document(session, await readable(session, doc))
    assert len(log.at("error")) == 1
    message, fields = log.at("error")[0]
    assert "could not be downloaded" in message
    assert fields | {"doc": str(doc), "company": str(seeded.company_id), "reason": "download_failed: Object not found"} == fields
    # The job's later attempts meet the same failure on a row already stamped with it: a warning, not a second report.
    await store.read_and_store_document(session, await readable(session, doc))
    assert len(log.at("error")) == 1
    assert any("could not be downloaded" in m and f["doc"] == str(doc) for m, f in log.at("warn"))

  async def test_never_stamps_a_document_because_the_model_provider_is_down(self, session: AsyncSession, seeded: Seeded, reading: Reading) -> None:
    doc = await insert_doc(session, seeded)
    reading.raises = RuntimeError("503 Bedrock is unable to process your request.")
    reading.raises.status = 503  # type: ignore[attr-defined]
    out = await store.read_and_store_document(session, await readable(session, doc))
    assert out == {"status": "error", "reason": "reader_unavailable: 503 Bedrock is unable to process your request."}
    stamped = await doc_row(session, doc)
    assert (stamped["pages_read_at"], stamped["read_error"]) == (None, None)

  async def test_never_stamps_a_document_because_the_reader_itself_could_not_be_loaded(self, session: AsyncSession, seeded: Seeded, reading: Reading) -> None:
    doc = await insert_doc(session, seeded)
    reading.raises = ReaderUnavailableError("pdf_text", "Cannot find native binding")
    out = await store.read_and_store_document(session, await readable(session, doc))
    assert out == {"status": "error", "reason": "reader_unavailable: pdf_text: Cannot find native binding"}
    # No write at all: pages_read_at stays null, so the backfill reads it once the reader is there.
    stamped = await doc_row(session, doc)
    assert (stamped["pages_read_at"], stamped["read_error"]) == (None, None)
    assert await stored_pages(session, doc) == []

  async def test_still_stamps_a_failure_that_is_about_the_document(self, session: AsyncSession, seeded: Seeded, reading: Reading) -> None:
    doc = await insert_doc(session, seeded)
    reading.raises = ValueError("invalid PDF structure")
    assert await store.read_and_store_document(session, await readable(session, doc)) == {"status": "error", "reason": "read_failed: invalid PDF structure"}
    assert (await doc_row(session, doc))["read_error"] == "read_failed: invalid PDF structure"

  # Port cases: the real router under the store, its page readers stood in for. A page that fails inside the router's
  # page tasks reaches the store as its own error (Promise.all's rejection), not as the task group's ExceptionGroup.

  async def test_port_stamps_a_scanned_page_the_model_failed_on_with_the_models_own_message(
    self, session: AsyncSession, seeded: Seeded, reading: Reading, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    oversized = "400 messages.0.content.0.image.source.base64: image exceeds 5 MB maximum: 6721660 bytes > 5242880 bytes"
    real_router_with_pages(monkeypatch, RuntimeError(oversized))
    doc = await insert_doc(session, seeded)
    assert await store.read_and_store_document(session, await readable(session, doc)) == {"status": "error", "reason": f"read_failed: {oversized}"}
    stamped = await doc_row(session, doc)
    assert stamped["read_error"] == f"read_failed: {oversized}"
    # Which is the stamp the on-demand rule knows a later reader cures.
    assert lanes.needs_read_on_demand(stamped) is True

  async def test_port_leaves_unread_a_document_whose_page_task_found_the_reader_missing(
    self, session: AsyncSession, seeded: Seeded, reading: Reading, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    real_router_with_pages(monkeypatch, ReaderUnavailableError("pdf_text", "Cannot find native binding"))
    doc = await insert_doc(session, seeded)
    out = await store.read_and_store_document(session, await readable(session, doc))
    assert out == {"status": "error", "reason": "reader_unavailable: pdf_text: Cannot find native binding"}
    stamped = await doc_row(session, doc)
    assert (stamped["pages_read_at"], stamped["read_error"]) == (None, None)

  async def test_port_reads_a_csv_upload_into_one_page_now_that_the_router_names_its_format(
    self, session: AsyncSession, seeded: Seeded, reading: Reading, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # The real router and office reader: text/csv is an office type, and AnyDoc could not tell CSV from its bytes, so
    # every CSV upload was stamped read_failed until office.ts named the format from the type.
    monkeypatch.setattr(router, "read_document_bytes", _REAL_READ_DOCUMENT_BYTES)

    async def download_csv(storage_path: str, _company_id: Any) -> bookkeeping.StoredObject:
      return bookkeeping.StoredObject(data=b"Konto;Belopp\n1930;100\n", resolved_path=storage_path)

    # The `reading` fixture's download answers %PDF- bytes, which the office lane reads as a PDF: this case downloads
    # the CSV instead.
    monkeypatch.setattr(bookkeeping, "download_document_object", download_csv)
    doc = await insert_doc(session, seeded, mime_type="text/csv", file_name="export.csv")
    assert await store.read_and_store_document(session, await readable(session, doc)) == {"status": "read", "pages": 1, "reader": "office"}
    stamped = await doc_row(session, doc)
    assert (stamped["read_error"], stamped["page_count"]) == (None, 1)
    assert [p["text"] for p in await stored_pages(session, doc)] == ["| Konto | Belopp |\n| --- | --- |\n| 1930 | 100 |"]


_REAL_READ_DOCUMENT_BYTES = router.read_document_bytes


def real_router_with_pages(monkeypatch: pytest.MonkeyPatch, failure: Exception) -> None:
  """The real router over a two-page scan whose second page fails with `failure`."""
  monkeypatch.setattr(router, "read_document_bytes", _REAL_READ_DOCUMENT_BYTES)

  async def read_pdf_text_layer(_data: bytes) -> pdf.PdfReadResult:
    return pdf.PdfReadResult(pages=[], pages_needing_vision=[1, 2], page_count=2)

  async def extract_single_page_pdf(_data: bytes, page_no: int) -> bytes:
    if page_no == 2 and isinstance(failure, ReaderUnavailableError):
      raise failure
    return b"%PDF-page"

  async def transcribe_with_model(document: Any, *, tier: Any = None) -> vision.VisionOutcome:
    if document.file_name == "page-2.pdf":
      raise failure
    return vision.VisionOk(text="Sida")

  monkeypatch.setattr(pdf, "read_pdf_text_layer", read_pdf_text_layer)
  monkeypatch.setattr(pdf, "extract_single_page_pdf", extract_single_page_pdf)
  monkeypatch.setattr(vision, "transcribe_with_model", transcribe_with_model)


# A reading the provider did not answer is tried again, and nothing counted the tries: a scan too long for one run was
# read from the start every five minutes for as long as it existed. The database counts them, once per wait (the
# ported note_document_read_unavailable runs for real here; the TS mocked the RPC's answer); this is what the reader
# does with the count. A count of n is a row whose last wait is over with n - 1 failures noted.


async def _noted(session: AsyncSession, doc: UUID, failures: int, *, wait_over: bool = True, pages_read_days_ago: int | None = None) -> None:
  await session.execute(
    text(f"""
      UPDATE document_attachments
         SET read_failures = :n,
             read_retry_after = now() {"-" if wait_over else "+"} interval '1 minute',
             pages_read_at = CASE WHEN CAST(:p AS integer) IS NULL THEN NULL ELSE now() - make_interval(days => CAST(:p AS integer)) END
       WHERE id = :d
    """),
    {"n": failures, "d": doc, "p": pages_read_days_ago},
  )


async def _count(session: AsyncSession, doc: UUID) -> tuple[int, float]:
  """The count and its wait from now, in minutes."""
  found = await row(session, "SELECT read_failures, EXTRACT(epoch FROM read_retry_after - now()) / 60 AS wait FROM document_attachments WHERE id = :d", d=doc)
  assert found is not None
  return found["read_failures"], float(found["wait"])


@dataclass
class Notes:
  calls: list[tuple[str, list[int]]] = field(default_factory=list)


@pytest.fixture
def notes(monkeypatch: pytest.MonkeyPatch) -> Notes:
  n = Notes()
  real = repository.note_document_read_unavailable

  async def note(session: Any, document_id: str, backoff: list[int]) -> Any:
    n.calls.append((document_id, list(backoff)))
    return await real(session, document_id, backoff)

  monkeypatch.setattr(repository, "note_document_read_unavailable", note)
  return n


class TestReadingsTheProviderDidNotAnswer:
  async def test_counts_the_reading_with_the_waits_before_the_next_tries_and_leaves_the_document_unstamped(
    self, session: AsyncSession, seeded: Seeded, reading: Reading, log: Log, notes: Notes
  ) -> None:
    doc = await insert_doc(session, seeded)
    await _noted(session, doc, 1)
    reading.raises = no_answer()
    out = await store.read_and_store_document(session, await readable(session, doc))
    assert out == {"status": "error", "reason": "reader_unavailable: Bedrock is unable to process your request."}
    # The queue's outage backoff, then a day: five take at least 7.5 hours, and a document given up on is tried daily.
    assert notes.calls == [(str(doc), [30, 60, 120, 240, 1440])]
    assert await _count(session, doc) == (2, 60.0)
    stamped = await doc_row(session, doc)
    assert (stamped["pages_read_at"], stamped["read_error"]) == (None, None)
    assert log.at("error") == []

  async def test_gives_the_document_up_when_the_fifth_reading_in_a_row_counted_it_stays_unread_marked_reported_once(
    self, session: AsyncSession, seeded: Seeded, reading: Reading, log: Log
  ) -> None:
    doc = await insert_doc(session, seeded)
    await _noted(session, doc, 4)
    reading.raises = AiCallTimeoutError("call_limit", 120_000)
    out = await store.read_and_store_document(session, await readable(session, doc))
    assert out["status"] == "error"
    assert out["reason"].startswith("read_failed: gave up after 5 readings without an answer: Request timed out")
    # read_error only: pages_read_at stays NULL, so the backfill takes it again after its day and a question reads it.
    stamped = await doc_row(session, doc)
    assert (stamped["pages_read_at"], stamped["read_error"]) == (None, READ_GAVE_UP)
    assert len(log.at("error")) == 1
    message, fields = log.at("error")[0]
    assert "given up on" in message
    assert fields | {"doc": str(doc), "company": str(seeded.company_id), "unanswered": 5} == fields

  async def test_never_gives_up_on_a_retry_inside_a_wait_a_one_minute_burst_while_someone_watches_the_upload_is_one_failure(
    self, session: AsyncSession, seeded: Seeded, reading: Reading, log: Log
  ) -> None:
    doc = await insert_doc(session, seeded)
    # The count already stands at five: this failure did not count, so it decides nothing.
    await _noted(session, doc, 5, wait_over=False)
    reading.raises = no_answer()
    out = await store.read_and_store_document(session, await readable(session, doc))
    assert out["reason"].startswith("reader_unavailable: ")
    assert (await doc_row(session, doc))["read_error"] is None
    assert (await _count(session, doc))[0] == 5
    assert log.at("error") == []

  async def test_never_marks_a_document_a_pass_already_stored_pages_for(self, session: AsyncSession, seeded: Seeded, reading: Reading, log: Log) -> None:
    doc = await insert_doc(session, seeded, read_error="partial:budget")
    await _noted(session, doc, 4, pages_read_days_ago=1)
    reading.raises = no_answer()
    out = await store.read_and_store_document(session, await readable(session, doc))
    assert out["reason"].startswith("reader_unavailable: ")
    assert (await doc_row(session, doc))["read_error"] == "partial:budget"
    assert log.at("error") == []

  async def test_loses_to_a_reading_that_landed_meanwhile_the_conditional_write_matched_no_row_nothing_is_reported(
    self, session: AsyncSession, seeded: Seeded, reading: Reading, log: Log
  ) -> None:
    doc = await insert_doc(session, seeded)
    await _noted(session, doc, 4)
    seen = await readable(session, doc)
    # Stamped by another pass after this reading fetched the row (before its last unanswered reading was noted).
    await _noted(session, doc, 4, pages_read_days_ago=1)
    reading.raises = no_answer()
    out = await store.read_and_store_document(session, seen)
    assert out["reason"].startswith("reader_unavailable: ")
    assert (await doc_row(session, doc))["read_error"] is None
    assert log.at("error") == []

  async def test_reports_a_document_given_up_on_only_the_first_time_its_daily_try_that_fails_again_warns(
    self, session: AsyncSession, seeded: Seeded, reading: Reading, log: Log, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    doc = await insert_doc(session, seeded, read_error=READ_GAVE_UP)
    await _noted(session, doc, 5)
    reading.raises = no_answer()
    writes: list[bool] = []
    real = repository.give_up_document_read

    async def give_up(session: Any, document_id: str, read_error: str, *, write: bool) -> repository.Fetched:
      writes.append(write)
      return await real(session, document_id, read_error, write=write)

    monkeypatch.setattr(repository, "give_up_document_read", give_up)
    out = await store.read_and_store_document(session, await readable(session, doc))
    assert out["reason"].startswith("read_failed: gave up after 6 ")
    assert log.at("error") == []
    assert any("still gets no answer" in m and f["doc"] == str(doc) for m, f in log.at("warn"))
    # The mark is there already: writing it again would only add an audit row a day. Only whether it is still unread.
    assert writes == [False]

  async def test_loses_a_daily_try_to_a_reading_that_landed_meanwhile_on_a_document_given_up_on_nothing_is_reported(
    self, session: AsyncSession, seeded: Seeded, reading: Reading, log: Log
  ) -> None:
    doc = await insert_doc(session, seeded, read_error=READ_GAVE_UP)
    await _noted(session, doc, 5)
    seen = await readable(session, doc)
    await _noted(session, doc, 5, pages_read_days_ago=1)
    reading.raises = no_answer()
    out = await store.read_and_store_document(session, seen)
    assert out["reason"].startswith("reader_unavailable: ")
    assert not any("still gets no answer" in m for m, _ in log.at("warn"))

  async def test_counts_a_reading_the_run_cut_after_it_had_its_time_that_is_the_document_that_does_not_fit(
    self, session: AsyncSession, seeded: Seeded, reading: Reading, notes: Notes
  ) -> None:
    doc = await insert_doc(session, seeded)
    reading.raises = AiCallTimeoutError("run_deadline", 275_000)
    readable_doc = await readable(session, doc)
    await with_ai_deadline(time.time() * 1000 + 275_000, lambda: store.read_and_store_document(session, readable_doc))
    assert len(notes.calls) == 1

  async def test_does_not_count_a_reading_the_run_cut_before_it_had_the_time_one_model_call_gets(
    self, session: AsyncSession, seeded: Seeded, reading: Reading, notes: Notes
  ) -> None:
    doc = await insert_doc(session, seeded)
    await _noted(session, doc, 4)
    reading.raises = AiCallTimeoutError("run_deadline", 90_000)
    readable_doc = await readable(session, doc)
    out = await with_ai_deadline(time.time() * 1000 + 90_000, lambda: store.read_and_store_document(session, readable_doc))
    assert out["reason"].startswith("reader_unavailable: ")
    assert notes.calls == []

  async def test_takes_the_time_one_call_gets_from_the_deployments_limit_never_more_than_the_default(
    self, session: AsyncSession, seeded: Seeded, reading: Reading, notes: Notes, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    reading.raises = AiCallTimeoutError("run_deadline", 90_000)
    # A deployment whose calls get a minute: 90 s at the start was more than a call's time, so the cut counts.
    monkeypatch.setattr(settings, "AI_CALL_TIMEOUT_SECONDS", "60")
    first = await readable(session, await insert_doc(session, seeded))
    await with_ai_deadline(time.time() * 1000 + 90_000, lambda: store.read_and_store_document(session, first))
    assert len(notes.calls) == 1
    # A self-host whose calls get ten minutes, longer than any run has: a reading with 200 s still counts.
    monkeypatch.setattr(settings, "AI_CALL_TIMEOUT_SECONDS", "600")
    second = await readable(session, await insert_doc(session, seeded))
    await with_ai_deadline(time.time() * 1000 + 200_000, lambda: store.read_and_store_document(session, second))
    assert len(notes.calls) == 2

  async def test_does_not_count_a_reader_that_could_not_be_loaded_the_deployment_is_broken_not_the_document(
    self, session: AsyncSession, seeded: Seeded, reading: Reading, notes: Notes
  ) -> None:
    doc = await insert_doc(session, seeded)
    reading.raises = ReaderUnavailableError("pdf_text", "Cannot find native binding")
    out = await store.read_and_store_document(session, await readable(session, doc))
    assert out["reason"].startswith("reader_unavailable: ")
    assert notes.calls == []

  async def test_leaves_the_document_as_before_when_the_count_cannot_be_kept(
    self, session: AsyncSession, seeded: Seeded, reading: Reading, log: Log, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def refused(_session: Any, _document_id: str, _backoff: list[int]) -> repository.Fetched:
      return repository.Fetched(rows=[], error={"message": "new row violates the period lock"})

    monkeypatch.setattr(repository, "note_document_read_unavailable", refused)
    doc = await insert_doc(session, seeded)
    reading.raises = no_answer()
    out = await store.read_and_store_document(session, await readable(session, doc))
    assert out["reason"].startswith("reader_unavailable: ")
    stamped = await doc_row(session, doc)
    assert (stamped["pages_read_at"], stamped["read_error"], stamped["read_failures"]) == (None, None, 0)
    assert log.at("error") == []


class TestStorableText:
  async def test_drops_what_postgres_cannot_hold_and_keeps_the_text_tabs_and_newlines(self) -> None:
    assert store.storable_text("Hyra\u0000 19 300 kr\n\tper månad\u0007") == "Hyra 19 300 kr\n\tper månad"
    # An unpaired surrogate becomes the replacement character; a real pair (an emoji) is left alone.
    assert store.storable_text("a\ud83db") == "a�b"
    assert store.storable_text("ok \U0001f600") == "ok \U0001f600"

  async def test_is_applied_to_the_page_text_and_to_every_position_box_before_the_insert(self, session: AsyncSession, seeded: Seeded, reading: Reading) -> None:
    doc = await insert_doc(session, seeded)
    reading.outcome = ReadOk(
      reader="pdf_text", page_count=1, pages=[page(1, "pdf_text", "Sum\u0000ma", words=[WordBox(t="Sum\u0000ma", x0=1, y0=1, x1=2, y1=2)])]
    )
    await store.read_and_store_document(session, await readable(session, doc))
    inserted = (await stored_pages(session, doc))[0]
    assert inserted["text"] == "Summa"
    assert inserted["words"][0]["t"] == "Summa"


class TestReadsAPhotoFromItsKeptPreview:
  async def test_sends_the_viewers_jpeg_to_the_model_and_never_downloads_the_original(self, session: AsyncSession, seeded: Seeded, reading: Reading) -> None:
    doc = await insert_doc(session, seeded, mime_type="image/heic")
    reading.preview = b"jpeg-preview"
    reading.outcome = ReadOk(reader="claude_vision", page_count=1, pages=[page(1, "claude_vision", "Kvitto")])
    out = await store.read_and_store_document(session, await readable(session, doc))
    assert out["status"] == "read" and out["pages"] == 1
    assert reading.downloads == []
    assert reading.calls[0][:2] == (b"jpeg-preview", "image/jpeg")


# ── store.test.ts: readUnreadDocuments ──────────────────────────────────────────────────────────────────────────


@dataclass
class Candidates:
  calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)


@pytest.fixture
def candidates(monkeypatch: pytest.MonkeyPatch) -> Candidates:
  """The ported candidate RPCs, run for real and recorded."""
  c = Candidates()
  retry, backfill = repository.document_retry_candidates, repository.document_backfill_candidates

  async def retry_candidates(session: Any, reasons: list[str], limit: int | None) -> Any:
    c.calls.append(("document_retry_candidates", {"p_reasons": reasons, "p_limit": limit}))
    return await retry(session, reasons, limit)

  async def backfill_candidates(session: Any, limit: int | None) -> Any:
    c.calls.append(("document_backfill_candidates", {"p_limit": limit}))
    return await backfill(session, limit)

  monkeypatch.setattr(repository, "document_retry_candidates", retry_candidates)
  monkeypatch.setattr(repository, "document_backfill_candidates", backfill_candidates)
  return c


class TestReadUnreadDocuments:
  async def test_retries_the_gated_rows_of_every_company_asking_for_no_company_in_particular(
    self, session: AsyncSession, seeded: Seeded, reading: Reading, candidates: Candidates
  ) -> None:
    await insert_doc(session, seeded, mime_type="image/jpeg", pages_read_at="2026-09-01T00:00:00Z", read_error="ai_gated")
    reading.outcome = read_ok((1, "claude_vision"))
    assert await store.read_unread_documents(session, 10) == {"processed": 1, "read": 1, "skipped": 0, "errors": 0}
    assert len(reading.calls) == 1
    assert reading.calls[0][1:] == ("image/jpeg", ReadOptions(allow_model=True, max_model_pages=None))
    # Through the function that leaves out rows the stamp cannot land on (a locked period), for no company in particular.
    name, args = candidates.calls[0]
    assert name == "document_retry_candidates"
    assert "ai_gated" in args["p_reasons"] and args["p_limit"] == 40

  async def test_never_asks_for_rollout_rows_nobody_goes_first_now_that_the_shelf_is_on_for_everyone(
    self, session: AsyncSession, seeded: Seeded, reading: Reading, candidates: Candidates
  ) -> None:
    await insert_doc(session, seeded, mime_type="application/octet-stream")
    assert await store.read_unread_documents(session, 10) == {"processed": 1, "read": 0, "skipped": 1, "errors": 0}
    assert [name for name, _ in candidates.calls] == ["document_retry_candidates", "document_backfill_candidates"]

  async def test_stops_between_documents_once_the_time_budget_is_spent(self, session: AsyncSession, seeded: Seeded, reading: Reading) -> None:
    await insert_doc(session, seeded)
    await insert_doc(session, seeded)
    reading.outcome = read_ok((1, "pdf_text"))
    assert await store.read_unread_documents(session, 10, deadline_at=time.time() * 1000) == {"processed": 0, "read": 0, "skipped": 0, "errors": 0}

  async def test_starts_no_document_at_or_after_the_deadline_in_the_retry_pass_or_the_unread_one(
    self, session: AsyncSession, seeded: Seeded, reading: Reading, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    now = 1_000.0
    monkeypatch.setattr(store, "_now_ms", lambda: now)

    async def a_minute_each(_data: bytes, _mime: str | None, _opts: ReadOptions | None = None) -> ReadOk:
      nonlocal now
      now += 60_000
      return read_ok((1, "pdf_text"))

    monkeypatch.setattr(router, "read_document_bytes", a_minute_each)
    for n in (1, 2):
      await insert_doc(session, seeded, pages_read_at=days_ago(n), read_error="ai_gated")
    for _ in range(3):
      await insert_doc(session, seeded)
    # Deadline at 150 s: r1 starts at 0, r2 at 60, u1 at 120; u2 would start at 180.
    assert await store.read_unread_documents(session, 10, deadline_at=151_000) == {"processed": 3, "read": 3, "skipped": 0, "errors": 0}

  async def test_walks_the_unread_batch_and_counts_outcomes(self, session: AsyncSession, seeded: Seeded, reading: Reading, candidates: Candidates) -> None:
    await insert_doc(session, seeded, mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    await insert_doc(session, seeded, mime_type="application/octet-stream")
    reading.outcome = ReadOk(reader="office", page_count=1, pages=[page(1, "office")])
    assert await store.read_unread_documents(session, 10) == {"processed": 2, "read": 1, "skipped": 1, "errors": 0}
    # The unread batch comes from the one function that knows which rows the stamp can land on.
    assert ("document_backfill_candidates", {"p_limit": 10}) in candidates.calls

  async def test_commits_each_document_once_it_is_counted(self, session: AsyncSession, seeded: Seeded, reading: Reading) -> None:
    """The port's case: each PostgREST write of the TS was its own commit; the cron hands its commit in so one
    document's failure never takes the batch's reads with it."""
    await insert_doc(session, seeded)
    await insert_doc(session, seeded, mime_type="application/octet-stream")
    reading.outcome = read_ok((1, "pdf_text"))
    commits: list[int] = []
    counted: list[int] = []

    async def commit() -> None:
      commits.append(len(await rows(session, "SELECT id FROM document_attachments WHERE pages_read_at IS NOT NULL AND company_id = :c", c=seeded.company_id)))

    async def on_read(_doc: dict[str, Any], _out: dict[str, Any]) -> None:
      counted.append(1)

    assert (await store.read_unread_documents(session, 10, on_read=on_read, commit=commit))["processed"] == 2
    # One commit per document, each after its stamp.
    assert commits == [1, 2]
    assert counted == [1]

  async def test_goes_on_to_the_next_document_when_the_provider_fails_one_the_same_document_no_longer_heads_every_run_alone(
    self, session: AsyncSession, seeded: Seeded, reading: Reading, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    docs = [await insert_doc(session, seeded, created_at=days_ago(n)) for n in (1, 2, 3)]
    _fail_first(monkeypatch, reading)
    assert await store.read_unread_documents(session, 10) == {"processed": 3, "read": 2, "skipped": 0, "errors": 1}
    # The failed one is not stamped: it stays unread for the next run.
    assert [(await doc_row(session, d))["pages_read_at"] is not None for d in docs] == [False, True, True]

  async def test_goes_on_in_the_retry_pass_too_and_into_the_unread_pass_after_it(
    self, session: AsyncSession, seeded: Seeded, reading: Reading, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await insert_doc(session, seeded)
    for n in (1, 2):
      await insert_doc(session, seeded, pages_read_at=days_ago(n), read_error="ai_gated")
    _fail_first(monkeypatch, reading)
    assert await store.read_unread_documents(session, 10) == {"processed": 3, "read": 2, "skipped": 0, "errors": 1}

  async def test_stops_the_batch_once_the_missing_reader_has_failed_three_documents_in_a_row_leaving_the_rest_unread(
    self, session: AsyncSession, seeded: Seeded, reading: Reading
  ) -> None:
    docs = [await insert_doc(session, seeded) for _ in range(5)]
    reading.raises = ReaderUnavailableError("pdf_text", "Cannot find native binding")
    assert await store.read_unread_documents(session, 10) == {"processed": 3, "read": 0, "skipped": 0, "errors": 3}
    assert len(reading.calls) == 3
    for doc in docs:
      assert (await doc_row(session, doc))["pages_read_at"] is None

  async def test_stops_for_the_run_when_the_retry_pass_met_the_provider_down_the_unread_pass_is_not_started(
    self, session: AsyncSession, seeded: Seeded, reading: Reading, candidates: Candidates
  ) -> None:
    await insert_doc(session, seeded)
    for n in (1, 2, 3, 4):
      await insert_doc(session, seeded, pages_read_at=days_ago(n), read_error="ai_gated")
    reading.raises = no_answer()
    assert await store.read_unread_documents(session, 10) == {"processed": 3, "read": 0, "skipped": 0, "errors": 3}
    assert "document_backfill_candidates" not in [name for name, _ in candidates.calls]


def _fail_first(monkeypatch: pytest.MonkeyPatch, reading: Reading) -> None:
  """The router fails its first document as the provider would, and reads every later one."""

  async def read_document_bytes(data: bytes, mime: str | None, opts: ReadOptions | None = None) -> ReadOk:
    reading.calls.append((data, mime, opts or ReadOptions()))
    if len(reading.calls) == 1:
      raise no_answer()
    return read_ok((1, "pdf_text"))

  monkeypatch.setattr(router, "read_document_bytes", read_document_bytes)


# ── store-lanes.test.ts ─────────────────────────────────────────────────────────────────────────────────────────

_BASE = {
  "id": "doc-1",
  "company_id": "co-1",
  "storage_path": "documents/co-1/a.pdf",
  "mime_type": "application/pdf",
  "pages_read_at": None,
  "read_error": None,
  "doc_type": None,
  "journal_entry_id": None,
  "journal_entry_line_id": None,
}


class TestPlanForDocument:
  async def test_follows_the_lanes(self, arkiv_fake: ArkivFake) -> None:
    """Live in full, tied history text only, loose history one page, an acting type in full on the second pass."""
    plan = store.plan_for_document
    assert plan({**_BASE, "created_at": days_ago(2)}, NOW) == ReadPlan(lane="live", allow_model=True, max_model_pages=None)
    assert plan({**_BASE, "created_at": days_ago(90), "journal_entry_id": "je"}, NOW) == ReadPlan(
      lane="history_tied", allow_model=False, max_model_pages=None, tier="extraction"
    )
    assert plan({**_BASE, "created_at": days_ago(90)}, NOW) == ReadPlan(lane="history_loose", allow_model=True, max_model_pages=1, tier="extraction")
    capped = {**_BASE, "created_at": days_ago(90), "pages_read_at": "x", "read_error": "partial:budget"}
    assert plan({**capped, "doc_type": "agreement.loan"}, NOW) == ReadPlan(lane="history_loose", allow_model=True, max_model_pages=None, tier="extraction")
    assert plan({**capped, "doc_type": "receipt"}, NOW) is None
    # The shelf is on for every company: a company nobody listed is read the same way.
    arkiv_fake.rollout = ["someone-else"]
    assert plan({**_BASE, "created_at": days_ago(90)}, NOW) == ReadPlan(lane="history_loose", allow_model=True, max_model_pages=1, tier="extraction")


class TestTheMeter:
  async def test_counts_every_page_read_and_the_vision_pages_once_more(
    self, session: AsyncSession, seeded: Seeded, reading: Reading, arkiv_fake: ArkivFake
  ) -> None:
    doc = await insert_doc(session, seeded, created_at=days_ago(1))
    reading.outcome = read_ok((1, "pdf_text"), (2, "claude_vision"), (3, "claude_vision"))
    out = await store.read_and_store_document(session, await readable(session, doc), allow_model=True, max_model_pages=1)
    assert out["status"] == "read" and out["pages"] == 3
    assert reading.calls[0][1:] == ("application/pdf", ReadOptions(allow_model=True, max_model_pages=1))
    company = str(seeded.company_id)
    assert arkiv_fake.usage == [(company, "pages_read", 3), (company, "pages_vision", 2)]


async def _usage_today(session: AsyncSession, seeded: Seeded, units: int) -> None:
  await session.execute(
    text("INSERT INTO arkiv_usage_daily (company_id, day, activity, units) VALUES (:c, CAST(CAST(:d AS text) AS date), 'pages_vision', :u)"),
    {"c": seeded.company_id, "d": NOW.date().isoformat(), "u": units},
  )


class TestTheLanesAndTheBudget:
  async def _unread_batch(self, session: AsyncSession, seeded: Seeded) -> dict[UUID, str]:
    entry = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    tied = await insert_doc(session, seeded, created_at=days_ago(61), journal_entry_id=entry)
    loose = await insert_doc(session, seeded, created_at=days_ago(60))
    new = await insert_doc(session, seeded, created_at=days_ago(1))
    return {tied: "tied", loose: "loose", new: "new"}

  def _opts_by_name(self, reading: Reading, names: dict[UUID, str], read: list[str]) -> dict[str, ReadOptions]:
    # The reads in the backfill's order are the documents newest first; name them by the stamp order of onRead.
    return dict(zip(read, [c[2] for c in reading.calls], strict=True))

  async def test_reads_the_unread_batch_by_lane_without_a_budget_history_from_text_layers_only_a_recent_document_in_full(
    self, session: AsyncSession, seeded: Seeded, reading: Reading
  ) -> None:
    names = await self._unread_batch(session, seeded)
    reading.outcome = read_ok((1, "pdf_text"))
    read: list[str] = []

    async def on_read(doc: dict[str, Any], _out: dict[str, Any]) -> None:
      read.append(names[UUID(doc["id"])])

    counts = await store.read_unread_documents(session, 10, now=NOW, on_read=on_read)
    assert counts == {"processed": 3, "read": 3, "skipped": 0, "errors": 0}
    assert sorted(read) == ["loose", "new", "tied"]
    assert self._opts_by_name(reading, names, read) == {
      "tied": ReadOptions(allow_model=False, max_model_pages=None, tier="extraction"),
      "loose": ReadOptions(allow_model=False, max_model_pages=1, tier="extraction"),
      "new": ReadOptions(allow_model=True, max_model_pages=None),
    }

  async def test_gives_loose_history_its_one_model_page_only_under_a_budget(self, session: AsyncSession, seeded: Seeded, reading: Reading) -> None:
    names = await self._unread_batch(session, seeded)
    reading.outcome = read_ok((1, "pdf_text"))
    read: list[str] = []

    async def on_read(doc: dict[str, Any], _out: dict[str, Any]) -> None:
      read.append(names[UUID(doc["id"])])

    await store.read_unread_documents(session, 10, now=NOW, budget_pages_per_day=4, on_read=on_read)
    assert self._opts_by_name(reading, names, read) == {
      "tied": ReadOptions(allow_model=False, max_model_pages=None, tier="extraction"),
      "loose": ReadOptions(allow_model=True, max_model_pages=1, tier="extraction"),
      "new": ReadOptions(allow_model=True, max_model_pages=None),
    }

  async def test_leaves_gated_voucher_tied_history_alone_without_a_budget_and_spends_the_budget_on_it_when_there_is_one(
    self, session: AsyncSession, seeded: Seeded, reading: Reading
  ) -> None:
    entry = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    gated = {"created_at": days_ago(60), "journal_entry_id": entry, "read_error": "ai_gated", "mime_type": "image/jpeg"}
    await insert_doc(session, seeded, **gated, pages_read_at=days_ago(20))
    await insert_doc(session, seeded, **gated, pages_read_at=days_ago(10))
    reading.outcome = read_ok((1, "claude_vision"), (2, "claude_vision"))
    assert await store.read_unread_documents(session, 10, now=NOW) == {"processed": 0, "read": 0, "skipped": 0, "errors": 0}
    assert reading.calls == []

    await _usage_today(session, seeded, 3)
    assert await store.read_unread_documents(session, 10, now=NOW, budget_pages_per_day=4) == {"processed": 1, "read": 1, "skipped": 0, "errors": 0}
    assert len(reading.calls) == 1
    assert reading.calls[0][1:] == ("image/jpeg", ReadOptions(allow_model=True, max_model_pages=None, tier="extraction"))

  # accounted#18: the vision budget is read on the Swedish calendar day, the day record_arkiv_usage keys its adds on.
  # 23:30 UTC is already the next day in Stockholm, in summer (UTC+2) and in winter (UTC+1).
  @pytest.mark.parametrize(("season", "instant", "day"), [("summer", "2026-07-01T23:30:00Z", "2026-07-02"), ("winter", "2026-01-15T23:30:00Z", "2026-01-16")])
  async def test_the_budget_reads_the_vision_pages_spent_on_the_stockholm_day(
    self, session: AsyncSession, seeded: Seeded, reading: Reading, season: str, instant: str, day: str
  ) -> None:
    at = datetime.fromisoformat(instant)
    entry = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    tied = {"journal_entry_id": entry, "read_error": "ai_gated", "mime_type": "image/jpeg", "pages_read_at": (at - timedelta(days=1)).isoformat()}
    await insert_doc(session, seeded, created_at=(at - timedelta(days=60)).isoformat(), **tied)
    reading.outcome = read_ok((1, "claude_vision"))
    # The day's budget is spent on the Stockholm day: the UTC day, one earlier, has nothing spent.
    await session.execute(
      text("INSERT INTO arkiv_usage_daily (company_id, day, activity, units) VALUES (:c, CAST(CAST(:d AS text) AS date), 'pages_vision', 4)"),
      {"c": seeded.company_id, "d": day},
    )
    assert await store.read_unread_documents(session, 10, now=at, budget_pages_per_day=4) == {"processed": 0, "read": 0, "skipped": 0, "errors": 0}
    assert reading.calls == []

  async def test_finishes_a_loose_history_document_that_turned_out_to_be_an_acting_type_under_a_budget_and_skips_one_that_did_not(
    self, session: AsyncSession, seeded: Seeded, reading: Reading
  ) -> None:
    await insert_doc(session, seeded, created_at=days_ago(60), pages_read_at=days_ago(30), read_error="partial:ai_gated", doc_type="agreement.loan")
    await insert_doc(session, seeded, created_at=days_ago(60), pages_read_at=days_ago(20), read_error="partial:ai_gated", doc_type="receipt")
    await insert_doc(session, seeded, created_at=days_ago(60), pages_read_at=days_ago(10), read_error="ai_gated")
    reading.outcome = read_ok((1, "claude_vision"))
    # Without a budget the background never spends a model page on history: a question reads it.
    counts = await store.read_unread_documents(session, 10, now=NOW)
    assert (counts["processed"], counts["read"]) == (0, 0)
    assert reading.calls == []

    await _usage_today(session, seeded, 0)
    counts = await store.read_unread_documents(session, 10, now=NOW, budget_pages_per_day=10)
    assert (counts["processed"], counts["read"]) == (2, 2)
    assert [c[2] for c in reading.calls] == [
      ReadOptions(allow_model=True, max_model_pages=None, tier="extraction"),
      ReadOptions(allow_model=True, max_model_pages=1, tier="extraction"),
    ]


# ── on-demand.test.ts ───────────────────────────────────────────────────────────────────────────────────────────


@dataclass
class OnDemand:
  reads: list[dict[str, Any]] = field(default_factory=list)
  read_opts: list[dict[str, Any]] = field(default_factory=list)
  enqueued: list[tuple[str, str, str]] = field(default_factory=list)
  page_lookups: list[str] = field(default_factory=list)


@pytest.fixture
def demand(monkeypatch: pytest.MonkeyPatch) -> OnDemand:
  d = OnDemand()
  has_stored_pages = on_demand.has_stored_pages

  async def read_and_store_document(_session: Any, doc: dict[str, Any], **opts: Any) -> dict[str, Any]:
    d.reads.append(doc)
    d.read_opts.append(opts)
    return {"status": "read", "pages": 1}

  async def enqueue(_session: Any, company_id: Any, document_id: Any, kind: str) -> bool:
    d.enqueued.append((str(company_id), str(document_id), kind))
    return True

  async def stored_pages_lookup(session: Any, document_id: Any) -> bool:
    d.page_lookups.append(str(document_id))
    return await has_stored_pages(session, document_id)

  monkeypatch.setattr(store, "read_and_store_document", read_and_store_document)
  monkeypatch.setattr(documents_service, "enqueue_document_job", enqueue)
  monkeypatch.setattr(on_demand, "has_stored_pages", stored_pages_lookup)
  return d


class TestEnsureDocumentRead:
  async def _doc(self, session: AsyncSession, seeded: Seeded, **over: Any) -> UUID:
    entry = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    return await insert_doc(session, seeded, created_at="2024-03-01T10:00:00Z", journal_entry_id=entry, **over)

  async def test_does_not_read_again_a_document_whose_pages_are_stored_but_whose_stamp_the_period_lock_refused(
    self, session: AsyncSession, seeded: Seeded, demand: OnDemand
  ) -> None:
    doc = await self._doc(session, seeded)
    await insert_page(session, seeded, doc, 1, "sida ett")
    await insert_page(session, seeded, doc, 2, "sida två")
    assert await on_demand.ensure_document_read(session, seeded.company_id, str(doc)) == {"status": "skipped", "reason": "already_read"}
    assert demand.reads == []
    assert demand.page_lookups == [str(doc)]

  async def test_reads_a_document_with_no_pages_stored_and_queues_its_typing(self, session: AsyncSession, seeded: Seeded, demand: OnDemand) -> None:
    doc = await self._doc(session, seeded)
    assert await on_demand.ensure_document_read(session, seeded.company_id, str(doc)) == {"status": "read", "pages": 1}
    assert len(demand.reads) == 1
    assert demand.enqueued == [(str(seeded.company_id), str(doc), "classify")]

  async def test_reads_a_document_given_up_on_when_someone_asks_for_its_text_a_question_or_an_agent_is_a_try_of_its_own(
    self, session: AsyncSession, seeded: Seeded, demand: OnDemand
  ) -> None:
    # Given up on after five readings without an answer: still unread, read_error says why.
    doc = await insert_doc(session, seeded, read_error=READ_GAVE_UP)
    assert await on_demand.ensure_document_read(session, seeded.company_id, str(doc)) == {"status": "read", "pages": 1}
    assert [(d["id"], d["read_error"]) for d in demand.reads] == [(str(doc), READ_GAVE_UP)]
    assert demand.read_opts[0]["allow_model"] is True

  async def test_never_looks_for_pages_of_a_document_already_stamped_as_read(self, session: AsyncSession, seeded: Seeded, demand: OnDemand) -> None:
    doc = await self._doc(session, seeded, pages_read_at="2026-09-01T10:00:00Z")
    assert await on_demand.ensure_document_read(session, seeded.company_id, str(doc)) == {"status": "skipped", "reason": "already_read"}
    assert demand.page_lookups == []


# ── search.test.ts ──────────────────────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def searches(monkeypatch: pytest.MonkeyPatch) -> list[str]:
  queries: list[str] = []
  real = repository.search_document_pages

  async def recorded(session: Any, company_id: Any, query: str, limit: int = 20) -> Any:
    queries.append(query)
    return await real(session, company_id, query, limit)

  monkeypatch.setattr(repository, "search_document_pages", recorded)
  return queries


class TestSearchDocumentPages:
  async def test_returns_what_every_word_finds(self, session: AsyncSession, seeded: Seeded, searches: list[str]) -> None:
    doc = await insert_doc(session, seeded, file_name="Almilånedokument.pdf")
    await insert_page(session, seeded, doc, 6, "Almi kredit på 500 000 kr")
    hits = await search.search_document_pages(session, seeded.company_id, "Almi kredit", 10)
    assert [(h["document_id"], h["page_no"], h["file_name"]) for h in hits] == [(str(doc), 6, "Almilånedokument.pdf")]
    assert searches == ["Almi kredit"]

  async def test_retries_a_query_of_several_words_with_any_of_them_when_all_of_them_find_nothing(
    self, session: AsyncSession, seeded: Seeded, searches: list[str]
  ) -> None:
    doc = await insert_doc(session, seeded, file_name="Almilånedokument.pdf")
    await insert_page(session, seeded, doc, 6, "Almi kredit på 500 000 kr")
    hits = await search.search_document_pages(session, seeded.company_id, "Almi lån", 10)
    assert [h["document_id"] for h in hits] == [str(doc)]
    assert searches == ["Almi lån", "Almi or lån"]

  async def test_does_not_retry_a_single_word_and_throws_when_the_search_fails(
    self, session: AsyncSession, seeded: Seeded, searches: list[str], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    assert await search.search_document_pages(session, seeded.company_id, "Almi", 10) == []
    assert searches == ["Almi"]

    async def failing(*_args: Any, **_kwargs: Any) -> Any:
      raise RuntimeError("syntax error in tsquery")

    monkeypatch.setattr(repository, "search_document_pages", failing)
    with pytest.raises(RuntimeError, match="^page search failed: syntax error in tsquery$"):
      await search.search_document_pages(session, seeded.company_id, "Almi", 10)
