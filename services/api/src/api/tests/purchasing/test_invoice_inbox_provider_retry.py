"""Port of src/extensions/general/invoice-inbox/__tests__/provider-retry.test.ts (24): the sweep reads again only
documents whose reading failed because the AI provider could not take the call, at most three readings in all, with a
gap before each, and never over a person's edit.

The TS fed a queued Supabase mock and asserted the filters and payloads it saw. Here the items and documents are rows
and each case asserts what they hold afterwards; what the TS mocked outright (the reading, the AI status, the gates, the
supplier match, the history append, the bank look, the mirror) stays faked where the case is about the call.
"""

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.agent import service as agent_service
from api.audit.processing_history import AppendEventInput
from api.bookkeeping import document_service
from api.bookkeeping.storage_key import DocumentObjectDownload
from api.models.user import User
from api.supplier_invoices import mirror_extraction, provider_retry, upload_and_extract
from api.supplier_invoices.extract_invoice_fields import empty_result
from api.supplier_invoices.provider_retry import (
  PROVIDER_RETRY_BATCH,
  PROVIDER_RETRY_GAPS_MS,
  PROVIDER_RETRY_MAX_ATTEMPTS,
  PROVIDER_RETRY_WINDOW_MS,
  reading_retry_of,
  retry_provider_unavailable_readings,
)
from api.supplier_invoices.upload_and_extract import InboxReading
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.banking.conftest import insert_document, insert_inbox_item, refuse, replica
from api.tests.purchasing.si_fakes import insert_si, insert_supplier
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NOW_AT = datetime(2026, 10, 26, 12, tzinfo=UTC)
NOW = NOW_AT.timestamp() * 1000
SELECTED_AT = datetime(2026, 10, 26, 9, 0, 0, 123000, tzinfo=UTC)
SELECTED_UPDATED_AT = datetime(2026, 10, 26, 9, 0, 1, 456789, tzinfo=UTC)
FIRST = "failed:provider_unavailable"
SECOND = "failed:provider_unavailable:2"
NOTHING = {"attempted": 0, "read": 0, "unavailable": 0}


def read(**over: Any) -> InboxReading:
  extracted = empty_result()
  extracted["supplier"]["name"] = "Leverantören AB"
  extracted["totals"]["total"] = 1250
  return InboxReading(**{"extracted": extracted, "raw_text": '{"supplier":{}}', "model": "claude-x", **over})


def unread(**over: Any) -> InboxReading:
  return read(extracted=empty_result(), raw_text=None, model=None, **over)


class Sweep:
  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company, user
    self.reading: InboxReading = read()
    self.jobs: list[dict[str, Any]] = []
    self.downloads: list[str] = []
    self.mirrored: list[tuple[str, dict[str, Any]]] = []
    self.history: list[AppendEventInput] = []
    self.bank_looks: list[tuple[str, str]] = []
    self.stamps_while_reading: list[str] = []
    self.during_reading: Any = None
    self.ai = True
    self.sandbox = False
    self.configured = True
    self.pages: int | None = 2
    self.supplier: str | None = None

  async def candidate(self, minute: int = 1, stamp: str = FIRST, *, document: dict[str, Any] | None = None, **columns: Any) -> tuple[str, str]:
    """One item filed at 08:<minute> whose document's last attempt started 09:00; its ids (item, document)."""
    document_id = await insert_document(self.session, self.company, self.user.id, file_name=f"{minute}.pdf")
    values = {"extraction_model": stamp, "extracted_at": SELECTED_AT, **(document or {})}
    async with replica(self.session):
      await self.session.execute(
        text(f"UPDATE document_attachments SET {', '.join(f'{k} = :{k}' for k in values)} WHERE id = :id"), {**values, "id": document_id}
      )
    item = await insert_inbox_item(
      self.session,
      self.company,
      self.user.id,
      **{
        "document_id": document_id,
        "correlation_id": uuid4(),
        "created_at": datetime(2026, 10, 26, 8, minute, tzinfo=UTC),
        "updated_at": SELECTED_UPDATED_AT,
        "extracted_data": json.dumps(empty_result()),
        **columns,
      },
    )
    return str(item), str(document_id)

  async def item(self, item_id: str) -> dict[str, Any]:
    return dict((await self.session.execute(text("SELECT * FROM invoice_inbox_items WHERE id = :id"), {"id": item_id})).mappings().one())

  async def stamp(self, document_id: str) -> str:
    return (await self.session.execute(text("SELECT extraction_model FROM document_attachments WHERE id = :id"), {"id": document_id})).scalar_one()

  async def run(self) -> dict[str, Any]:
    return dict(await retry_provider_unavailable_readings(self.session, NOW))


@pytest_asyncio.fixture
async def sweep(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> Sweep:
  s = Sweep(session, company, user)

  class OwnSession:
    async def __aenter__(self) -> AsyncSession:
      return session

    async def __aexit__(self, *_args: Any) -> None:
      return None

  async def read_for_inbox(_session: Any, job: dict[str, Any], _buffer: bytes) -> InboxReading:
    s.jobs.append(job)
    if s.during_reading is not None:
      await s.during_reading()
    return s.reading

  async def download(path: str, company_id: Any) -> DocumentObjectDownload:
    s.downloads.append(path)
    return DocumentObjectDownload(b"%PDF-1.7", None, path, "application/pdf")

  async def mirror(_session: Any, document_id: str, outcome: dict[str, Any]) -> None:
    s.mirrored.append((document_id, outcome))

  async def append(_session: Any, event: AppendEventInput) -> UUID:
    s.history.append(event)
    return uuid4()

  async def propose(_session: Any, company_id: Any, item_id: Any, *_args: Any) -> None:
    s.bank_looks.append((str(company_id), str(item_id)))

  async def has_ai(*_args: Any, **_kwargs: Any) -> bool:
    return s.ai

  async def is_sandbox(*_args: Any) -> bool:
    return s.sandbox

  async def match(*_args: Any) -> str | None:
    return s.supplier

  class Status:
    @property
    def configured(self) -> bool:
      return s.configured

  monkeypatch.setattr(provider_retry, "_own_session", OwnSession)
  monkeypatch.setattr(upload_and_extract, "read_for_inbox", read_for_inbox)
  monkeypatch.setattr(upload_and_extract, "is_sandbox_company", is_sandbox)
  monkeypatch.setattr(upload_and_extract, "count_pdf_pages", lambda _buffer: s.pages)
  monkeypatch.setattr(upload_and_extract, "max_pages_for_auto_extract", lambda: 8)
  monkeypatch.setattr(document_service, "download_document_object", download)
  monkeypatch.setattr(provider_retry, "mirror_extraction_to_document", mirror)
  monkeypatch.setattr(provider_retry, "append_processing_history_with_session", append)
  monkeypatch.setattr(provider_retry, "match_supplier_id", match)
  monkeypatch.setattr(agent_service, "propose_bank_match_for_inbox_item", propose)
  monkeypatch.setattr(provider_retry.capabilities, "has_capability", has_ai)
  monkeypatch.setattr(provider_retry.ai_config, "get_ai_status", Status)
  return s


class TestSelection:
  async def test_asks_only_for_provider_failures_under_the_cap_each_past_its_own_gap_among_open_uncorrected_items(
    self, sweep: Sweep, session: AsyncSession, company: UUID, user: User
  ) -> None:
    assert PROVIDER_RETRY_MAX_ATTEMPTS == 3
    assert PROVIDER_RETRY_GAPS_MS == (15 * 60 * 1000, 120 * 60 * 1000)
    assert PROVIDER_RETRY_WINDOW_MS == 14 * 24 * 60 * 60 * 1000
    selected = await provider_retry._select_candidates(session, NOW)
    assert selected == []

    minute, second = timedelta(minutes=1), timedelta(seconds=1)
    first_due, _ = await sweep.candidate(1, document={"extracted_at": NOW_AT - 15 * minute - second})
    second_due, _ = await sweep.candidate(2, SECOND, document={"extracted_at": NOW_AT - 120 * minute - second})
    invoice = await insert_si(session, company, user.id)
    for left_alone in (
      {"document": {"extracted_at": NOW_AT - 15 * minute + second}},
      {"stamp": SECOND, "document": {"extracted_at": NOW_AT - 120 * minute + second}},
      {"stamp": "failed:provider_unavailable:3"},
      {"stamp": "failed:no_raw_text"},
      {"document": {"extracted_data": "{}"}},
      {"status": "processing"},
      {"extraction_skipped": True},
      {"created_supplier_invoice_id": invoice},
      {"created_journal_entry_id": await posted_entry(session, company, user)},
      {"extracted_data": json.dumps({**empty_result(), "personFields": ["totals.total"]})},
      {"created_at": NOW_AT - timedelta(days=14) - second},
    ):
      await sweep.candidate(3, **left_alone)
    assert [row["id"] for row in await provider_retry._select_candidates(session, NOW)] == [first_due, second_due]

  async def test_reads_at_most_a_batch_per_pass_oldest_items_first(self, sweep: Sweep) -> None:
    for minute in (5, 6, 7):
      await sweep.candidate(minute)
    oldest = [(await sweep.candidate(minute, SECOND))[1] for minute in (1, 2, 3)]
    assert await sweep.run() == {"attempted": 3, "read": 3, "unavailable": 0}
    assert len(sweep.jobs) == PROVIDER_RETRY_BATCH
    assert sorted(document for document, _ in sweep.mirrored) == sorted(oldest)

  async def test_does_nothing_on_a_deployment_without_an_ai_backend(self, sweep: Sweep) -> None:
    _, document = await sweep.candidate()
    sweep.configured = False
    assert await sweep.run() == NOTHING
    assert sweep.jobs == []
    assert await sweep.stamp(document) == FIRST

  async def test_never_raises_a_failed_select_reads_nothing(self, sweep: Sweep, session: AsyncSession) -> None:
    await sweep.candidate()
    await session.execute(text("ALTER TABLE invoice_inbox_items RENAME COLUMN extraction_skipped TO extraction_skipped_gone"))
    assert await sweep.run() == NOTHING
    assert sweep.jobs == []


class TestOneRetry:
  async def test_claims_the_document_before_reading_the_next_attempt_is_counted_on_the_stamp_it_was_selected_with(self, sweep: Sweep) -> None:
    _, document = await sweep.candidate()

    async def look() -> None:
      sweep.stamps_while_reading.append(await sweep.stamp(document))

    sweep.during_reading = look
    await sweep.run()
    # The attempt is spent before the reading starts.
    assert sweep.stamps_while_reading == [SECOND]

  async def test_reads_no_file_whose_key_is_not_inside_the_item_company(self, sweep: Sweep, monkeypatch: pytest.MonkeyPatch, user: User) -> None:
    monkeypatch.undo()
    monkeypatch.setattr(provider_retry.ai_config, "get_ai_status", lambda: type("Status", (), {"configured": True})())

    async def yes(*_args: Any, **_kwargs: Any) -> bool:
      return True

    async def must_not_read(*_args: Any) -> InboxReading:
      raise AssertionError("read")

    monkeypatch.setattr(provider_retry.capabilities, "has_capability", yes)
    monkeypatch.setattr(upload_and_extract, "read_for_inbox", must_not_read)
    _, document = await sweep.candidate(1, SECOND, document={"storage_path": f"documents/{uuid4()}/{user.id}/1.pdf"})
    # The real download_document_object refuses the key before it reaches the store; the claimed stamp stands.
    assert await sweep.run() == {"attempted": 1, "read": 0, "unavailable": 0}
    assert await sweep.stamp(document) == "failed:provider_unavailable:3"

  async def test_reads_no_document_of_another_company_whatever_its_key(self, sweep: Sweep, session: AsyncSession, other_user: User) -> None:
    other = await make_company(session, other_user)
    _, document = await sweep.candidate(1, SECOND, document={"company_id": other, "storage_path": f"documents/{other_user.id}/1.pdf"})
    assert await sweep.run() == NOTHING
    assert sweep.downloads == [] and sweep.jobs == []
    # Not even claimed: the stamp stays as it was.
    assert await sweep.stamp(document) == SECOND

  async def test_writes_the_reading_onto_the_item_then_mirrors_it_to_the_document(self, sweep: Sweep, session: AsyncSession, company: UUID, user: User) -> None:
    sweep.supplier = await insert_supplier(session, company, user.id)
    item, document = await sweep.candidate(1, SECOND)
    assert await sweep.run() == {"attempted": 1, "read": 1, "unavailable": 0}
    assert sweep.downloads == [f"documents/{company}/{user.id}/{document}.pdf"]
    row = await sweep.item(item)
    assert str(row["matched_supplier_id"]) == sweep.supplier
    assert row["extracted_data"]["totals"]["total"] == 1250
    assert [(d, o["rawText"], o["model"]) for d, o in sweep.mirrored] == [(document, '{"supplier":{}}', "claude-x")]
    assert sweep.bank_looks == [(str(company), item)]
    [event] = sweep.history
    assert event.event_type == "DocumentExtractionRetried"
    assert str(event.correlation_id) == str(row["correlation_id"])
    assert event.actor == {"type": "system", "id": "invoice-inbox-sweep"}
    assert event.payload == {"inbox_item_id": item, "document_id": document, "attempt": 3, "outcome": "read", "reason": "provider_unavailable"}

  async def test_keeps_a_hand_picked_supplier_when_the_reading_matches_none(self, sweep: Sweep, session: AsyncSession, company: UUID, user: User) -> None:
    picked = await insert_supplier(session, company, user.id)
    item, _ = await sweep.candidate(matched_supplier_id=picked)
    await sweep.run()
    row = await sweep.item(item)
    assert str(row["matched_supplier_id"]) == picked
    assert row["extracted_data"]["totals"]["total"] == 1250

  async def test_drops_the_reading_when_the_item_changed_while_it_was_read(self, sweep: Sweep, session: AsyncSession) -> None:
    item, document = await sweep.candidate()

    async def edit() -> None:
      await session.execute(text("UPDATE invoice_inbox_items SET extracted_data = '{\"edited\": true}' WHERE id = :id"), {"id": item})

    sweep.during_reading = edit
    assert await sweep.run() == {"attempted": 1, "read": 0, "unavailable": 0}
    assert (await sweep.item(item))["extracted_data"] == {"edited": True}
    assert sweep.mirrored == [] and sweep.bank_looks == []
    # Only the claim touched the document.
    assert await sweep.stamp(document) == SECOND
    assert [e.payload["outcome"] for e in sweep.history] == ["refused"]

  async def test_reads_nothing_when_another_run_or_a_person_got_to_the_document_first(
    self, sweep: Sweep, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    item, document = await sweep.candidate()
    selected = await provider_retry._select_candidates(session, NOW)
    # Another run claimed the same attempt: only extracted_at tells.
    await session.execute(text("UPDATE document_attachments SET extracted_at = now() WHERE id = :id"), {"id": document})

    async def stale(*_args: Any) -> list[dict[str, Any]]:
      return selected

    monkeypatch.setattr(provider_retry, "_select_candidates", stale)
    assert await sweep.run() == NOTHING
    assert sweep.jobs == []
    assert await sweep.stamp(document) == FIRST
    assert (await sweep.item(item))["extracted_data"] == empty_result()

  async def test_keeps_the_claimed_stamp_when_the_provider_fails_again(self, sweep: Sweep) -> None:
    item, document = await sweep.candidate()
    sweep.reading = unread(failure="provider_unavailable")
    assert await sweep.run() == {"attempted": 1, "read": 0, "unavailable": 1}
    assert await sweep.stamp(document) == SECOND
    assert (await sweep.item(item))["updated_at"] == SELECTED_UPDATED_AT
    assert sweep.mirrored == []

  async def test_a_refused_write_is_a_dropped_reading_and_one_items_failure_leaves_the_others(self, sweep: Sweep, session: AsyncSession) -> None:
    """Not a TS case: the TS mocked no write error, and each retry ran in a promise of its own."""
    _, first = await sweep.candidate(1)
    await sweep.candidate(2)

    async def boom() -> None:
      if len(sweep.jobs) == 1:
        raise RuntimeError("socket closed")

    sweep.during_reading = boom
    assert await sweep.run() == {"attempted": 2, "read": 1, "unavailable": 0}
    assert await sweep.stamp(first) == SECOND
    sweep.during_reading = None
    item, _ = await sweep.candidate(3)
    async with refuse(session, "invoice_inbox_items"):
      assert await sweep.run() == {"attempted": 1, "read": 0, "unavailable": 0}
    assert (await sweep.item(item))["extracted_data"] == empty_result()


class TestNeverRetriesAnythingElse:
  async def test_stamps_a_failure_that_is_not_the_provider_as_no_raw_text_which_no_select_asks_for_again(self, sweep: Sweep) -> None:
    item, document = await sweep.candidate()
    sweep.reading = unread(failure="error")
    assert await sweep.run() == {"attempted": 1, "read": 0, "unavailable": 0}
    assert await sweep.stamp(document) == "failed:no_raw_text"
    assert (await sweep.item(item))["updated_at"] == SELECTED_UPDATED_AT
    assert await sweep.run() == NOTHING

  async def test_the_restamp_never_lands_on_a_document_that_got_a_reading_meanwhile(self, sweep: Sweep, session: AsyncSession) -> None:
    _, document = await sweep.candidate()
    sweep.reading = unread(failure="error")

    async def read_by_a_person() -> None:
      await session.execute(text("UPDATE document_attachments SET extracted_data = '{}' WHERE id = :id"), {"id": document})

    sweep.during_reading = read_by_a_person
    await sweep.run()
    assert await sweep.stamp(document) == SECOND

  async def test_stamps_a_skip_with_its_reason(self, sweep: Sweep) -> None:
    _, document = await sweep.candidate()
    sweep.reading = unread(extraction_skipped=True, skip_reason="too_many_pages")
    await sweep.run()
    assert await sweep.stamp(document) == "skipped:too_many_pages"
    assert [e.payload["outcome"] for e in sweep.history] == ["skipped"]

  @pytest.mark.parametrize("stamp", ["failed:no_raw_text", "failed:exception", "failed:provider_unavailable:3", "claude-sonnet-4-5"])
  async def test_leaves_a_document_stamped_otherwise_alone_even_if_a_select_returned_it(
    self, sweep: Sweep, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, stamp: str
  ) -> None:
    _, document = await sweep.candidate()
    [row] = await provider_retry._select_candidates(session, NOW)
    await session.execute(text("UPDATE document_attachments SET extraction_model = :m WHERE id = :id"), {"m": stamp, "id": document})

    async def returned(*_args: Any) -> list[dict[str, Any]]:
      return [{**row, "extraction_model": stamp}]

    monkeypatch.setattr(provider_retry, "_select_candidates", returned)
    assert await sweep.run() == NOTHING
    assert await sweep.stamp(document) == stamp
    assert sweep.jobs == []


class TestTheUploadPathGates:
  async def test_gives_a_company_without_the_ai_capability_the_skip_stamp_and_makes_no_call(self, sweep: Sweep) -> None:
    _, document = await sweep.candidate()
    sweep.ai = False
    await sweep.run()
    assert sweep.jobs == []
    assert await sweep.stamp(document) == "skipped:no_ai_entitlement"

  async def test_gives_a_sandbox_company_the_skip_stamp_and_makes_no_call(self, sweep: Sweep) -> None:
    _, document = await sweep.candidate()
    sweep.sandbox = True
    await sweep.run()
    assert sweep.jobs == []
    assert await sweep.stamp(document) == "skipped:sandbox"

  async def test_reads_a_long_pdf_through_the_same_page_gate_as_the_upload(self, sweep: Sweep, company: UUID) -> None:
    await sweep.candidate()
    sweep.pages = 12
    await sweep.run()
    [job] = sweep.jobs
    assert {k: job[k] for k in ("companyId", "pageCount", "gatedByPageCount", "maxAutoExtractPages")} == {
      "companyId": str(company),
      "pageCount": 12,
      "gatedByPageCount": True,
      "maxAutoExtractPages": 8,
    }

  async def test_reads_with_the_mail_the_item_came_with_as_its_upload_was_read(self, sweep: Sweep) -> None:
    received = datetime(2026, 11, 7, 7, 41, tzinfo=UTC)
    await sweep.candidate(1, email_subject="Your invoice of Nov 7, 2026", email_received_at=received)
    await sweep.candidate(2)
    await sweep.run()
    assert [job["emailContext"] for job in sweep.jobs] == [
      upload_and_extract.email_context_of({"subject": "Your invoice of Nov 7, 2026", "receivedAt": received}),
      {"subject": None, "receivedAt": None},
    ]
    assert sweep.jobs[0]["emailContext"]["receivedAt"].startswith("2026-11-07T07:41:00")


class TestReadingRetryOf:
  FILED = "2026-10-26T11:00:00.000Z"

  async def test_promises_a_reading_within_a_quarter_after_the_upload_failed_within_two_hours_after_one_retry(self) -> None:
    assert reading_retry_of(FIRST, self.FILED, NOW) == "scheduled"
    assert reading_retry_of(SECOND, self.FILED, NOW) == "scheduled_later"

  async def test_promises_nothing_more_at_the_cap_or_for_an_item_older_than_the_window(self) -> None:
    assert reading_retry_of("failed:provider_unavailable:3", self.FILED, NOW) == "exhausted"
    old = (NOW_AT - timedelta(milliseconds=PROVIDER_RETRY_WINDOW_MS + 1000)).isoformat()
    assert reading_retry_of(FIRST, old, NOW) == "exhausted"
    assert reading_retry_of(FIRST, None, NOW) == "exhausted"

  async def test_says_nothing_for_any_other_stamp(self) -> None:
    for stamp in ("failed:no_raw_text", "failed:exception", "skipped:sandbox", "claude-sonnet-4-5", None):
      assert reading_retry_of(stamp, self.FILED, NOW) is None


async def test_the_mirror_writes_the_reading_the_retry_hands_it(sweep: Sweep, monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> None:
  """The real mirror once: the document carries the reading and the model's stamp, so no later pass selects it."""
  monkeypatch.setattr(provider_retry, "mirror_extraction_to_document", mirror_extraction.mirror_extraction_to_document)
  _, document = await sweep.candidate()
  assert (await sweep.run())["read"] == 1
  assert await sweep.stamp(document) == "claude-x"
  total = await session.execute(text("SELECT extracted_data -> 'totals' ->> 'total' FROM document_attachments WHERE id = :id"), {"id": document})
  assert total.scalar_one() == "1250"
