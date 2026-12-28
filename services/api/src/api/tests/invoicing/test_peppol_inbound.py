"""Port of src/lib/invoices/__tests__/peppol-inbound.test.ts (58): the inbound Peppol archive, routing, listing sync and
reprocessing pass (invoicing.api.09, at head by invoicing.delta.10).

The TS queued Supabase answers and read back the update and insert payloads it recorded. Here the archive, the
registrations and the inbox items are real rows. A queued `{ error }` is a statement the database refuses
(refuse_statement: a trigger raising the TS's SQLSTATE and message); the `updates` and `inserts` fixtures record the
patches and rows the port writes, which is what the TS's `updates()` and `inserts()` read. Where the TS handed the pass
a row its own query would not return (the "belt and braces" cases), the read is patched to return it.
"""

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from api.common.logger import LogRecord, create_test_logger
from api.companies.scoping import company_scope
from api.invoices import peppol_inbound
from api.invoices.peppol_delivery import sha256_hex
from api.invoices.peppol_inbound import (
  PEPPOL_INBOUND_AWAITING_OWNER,
  PEPPOL_INBOUND_AWAITING_XML,
  PEPPOL_INBOUND_MAX_PAGES,
  PEPPOL_INBOUND_RECIPIENT_MISSING,
  PEPPOL_INBOUND_UNARCHIVABLE_PREFIX,
  PEPPOL_INBOUND_UNREADABLE,
  PEPPOL_INBOUND_XML_UNAVAILABLE,
  PeppolInboundArchiveError,
  PeppolInboundDelivery,
  PeppolInboundDeliveryResult,
  PeppolInboundReprocessResult,
  PeppolInboundSyncResult,
  PeppolInboundTerminalDocument,
  archive_inbound_peppol_message,
  is_peppol_inbound_sweep_run,
  order_inbound_messages_oldest_first,
  process_inbound_peppol_row,
  reprocess_inbound_peppol_documents,
  resolve_peppol_recipient_company,
  sync_inbound_peppol_documents,
  xml_miss_count,
  xml_miss_marker,
)
from api.invoices.peppol_inbound_ubl import parse_ubl_json_document
from api.invoices.peppol_transport import PeppolInboundListOptions, PeppolInboundMessage
from api.models.documents import PeppolInboundDocument
from api.models.user import User
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user
from api.tests.invoicing.conftest import insert_document
from api.tests.invoicing.peppol_rows import inbound_by_document, inbound_row, insert_inbound, insert_inbox_item, insert_registration, refuse_statement
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

QVALIA_MESSAGE: dict[str, Any] = json.loads((Path(__file__).parent / "fixtures" / "qvalia-inbound-invoice.json").read_text("utf-8"))

FETCHED_XML = "<Invoice><cbc:ID>20267497</cbc:ID></Invoice>"
NOW = datetime(2026, 9, 10, 12, 0, tzinfo=UTC)
NOW_ISO = "2026-09-10T12:00:00.000Z"
DOCUMENT_ID = "a5845a11-4e5a-4700-bca3-e670a6cd8a79"


def message(**overrides: Any) -> PeppolInboundMessage:
  values: dict[str, Any] = {
    "provider": "qvalia",
    "provider_document_id": DOCUMENT_ID,
    "document_type": "Invoice",
    "payload": QVALIA_MESSAGE,
    "received_at": "2026-08-21T13:55:00.000Z",
    **overrides,
  }
  return PeppolInboundMessage(**values)


class Transport:
  """The TS's makeTransport(): lists the Qvalia invoice and fetches FETCHED_XML unless told otherwise."""

  provider = "qvalia"
  tenant_id = "SE5595386219"

  def __init__(self, *, listing: Any = None, xml: Any = FETCHED_XML, lists: bool = True, consumes: bool = False) -> None:
    self.listing = listing if listing is not None else (lambda options: [message()] if options.document_type == "Invoice" else [])
    self.xml = xml
    self.list_calls: list[PeppolInboundListOptions] = []
    self.fetch_calls: list[tuple[str, str]] = []
    if consumes:
      self.inbound_listing_consumes = True
    if not lists:
      self.list_inbound_documents = None  # type: ignore[assignment]

  async def list_inbound_documents(self, options: PeppolInboundListOptions) -> list[PeppolInboundMessage]:
    self.list_calls.append(options)
    answer = self.listing(options)
    if isinstance(answer, Exception):
      raise answer
    return answer

  async def fetch_inbound_document_xml(self, provider_document_id: str, document_type: str) -> str | None:
    self.fetch_calls.append((provider_document_id, document_type))
    if isinstance(self.xml, Exception):
      raise self.xml
    return self.xml() if callable(self.xml) else self.xml

  def invoice_calls(self) -> list[PeppolInboundListOptions]:
    return [options for options in self.list_calls if options.document_type == "Invoice"]


def paged_listing(pages: list[list[PeppolInboundMessage]]) -> Any:
  """Invoice listing answered page by page; credit notes list nothing."""
  calls = {"n": 0}

  def answer(options: PeppolInboundListOptions) -> list[PeppolInboundMessage]:
    if options.document_type != "Invoice":
      return []
    page = pages[min(calls["n"], len(pages) - 1)]
    calls["n"] += 1
    return page

  return answer


class Deliverer:
  """The TS's vi.fn() deliverer: answers `result` (or raises it) and records each delivery."""

  def __init__(self, result: Any) -> None:
    self.result = result
    self.calls: list[PeppolInboundDelivery] = []

  async def __call__(self, delivery: PeppolInboundDelivery) -> PeppolInboundDeliveryResult:
    self.calls.append(delivery)
    if isinstance(self.result, Exception):
      raise self.result
    return self.result() if callable(self.result) else self.result


@pytest.fixture
def updates(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  """The patches written to peppol_inbound_documents, in order (the TS's updates())."""
  recorded: list[dict[str, Any]] = []
  real = peppol_inbound._update_row

  async def spy(session: AsyncSession, row_id: str, patch: dict[str, Any]) -> dict[str, Any]:
    recorded.append(dict(patch))
    return await real(session, row_id, patch)

  monkeypatch.setattr(peppol_inbound, "_update_row", spy)
  return recorded


@pytest.fixture
def inserts(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  """The rows inserted into peppol_inbound_documents, in order, refused ones included (the TS's inserts())."""
  recorded: list[dict[str, Any]] = []
  real = peppol_inbound._insert_row

  async def spy(session: AsyncSession, values: dict[str, Any]) -> dict[str, Any]:
    recorded.append(dict(values))
    return await real(session, values)

  monkeypatch.setattr(peppol_inbound, "_insert_row", spy)
  return recorded


@pytest.fixture
def scans(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
  """The normalised fallback scans of peppol_registrations."""
  recorded: list[tuple[str, str]] = []
  real = peppol_inbound._registrations_for_scheme

  async def spy(session: AsyncSession, provider: str, scheme: str) -> list[dict[str, Any]]:
    recorded.append((provider, scheme))
    return await real(session, provider, scheme)

  monkeypatch.setattr(peppol_inbound, "_registrations_for_scheme", spy)
  return recorded


@pytest.fixture
def registration_reads(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str]]:
  """Every routing lookup (provider, scheme, identifier)."""
  recorded: list[tuple[str, str, str]] = []
  real = peppol_inbound.resolve_peppol_recipient_company

  async def spy(session: AsyncSession, provider: str, scheme: str, identifier: str) -> str | None:
    recorded.append((provider, scheme, identifier))
    return await real(session, provider, scheme, identifier)

  monkeypatch.setattr(peppol_inbound, "resolve_peppol_recipient_company", spy)
  return recorded


class Clock:
  """Date.now(), for the passes' limits."""

  now: float = 0


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
  fake = Clock()
  monkeypatch.setattr(peppol_inbound, "_now_ms", lambda: fake.now)
  return fake


def sink_logger() -> tuple[Any, list[LogRecord]]:
  sink: list[LogRecord] = []
  return create_test_logger("test", sink), sink


def log() -> Any:
  return create_test_logger("test", [])


async def registered(session: AsyncSession, company: UUID, user: User) -> None:
  """A live registration for the Qvalia invoice's recipient, 0007:5595386219, digits-only."""
  await insert_registration(session, company, user.id)


DOCUMENT = parse_ubl_json_document(QVALIA_MESSAGE)
assert DOCUMENT is not None


class TestXmlMissMarkers:
  def test_round_trip_the_miss_count_and_are_never_mistaken_for_other_errors(self) -> None:
    assert xml_miss_marker(1) == "xml unavailable upstream (miss 1/3)"
    assert xml_miss_count(xml_miss_marker(2)) == 2
    assert xml_miss_count(None) == 0
    assert xml_miss_count("awaiting xml") == 0
    assert xml_miss_count(PEPPOL_INBOUND_XML_UNAVAILABLE) == 0


class TestOrderInboundMessagesOldestFirst:
  def test_sorts_by_received_at_ascending_keeps_listing_order_within_a_second_and_puts_unknown_timestamps_last(self) -> None:
    def at(document_id: str, received_at: str | None) -> PeppolInboundMessage:
      return message(provider_document_id=document_id, received_at=received_at)

    ordered = order_inbound_messages_oldest_first(
      [
        at("newest", "2026-09-10T10:00:02.000Z"),
        at("unknown", None),
        at("same-a", "2026-09-10T10:00:01.000Z"),
        at("garbage", "not a date"),
        at("oldest", "2026-09-10T10:00:00.000Z"),
        at("same-b", "2026-09-10T10:00:01.000Z"),
      ]
    )
    assert [m.provider_document_id for m in ordered] == ["oldest", "same-a", "same-b", "newest", "unknown", "garbage"]


@pytest.mark.asyncio
class TestResolvePeppolRecipientCompany:
  async def test_routes_hyphenated_and_16_prefixed_endpoint_ids_to_the_digits_only_registration_with_one_exact_read(
    self, session: AsyncSession, company: UUID, user: User, scans: list[tuple[str, str]]
  ) -> None:
    await registered(session, company, user)
    for identifier in ("559538-6219", "165595386219", "16 559538-6219", "5595386219"):
      assert await resolve_peppol_recipient_company(session, "qvalia", "0007", identifier) == str(company), identifier
    assert scans == []

  async def test_falls_back_to_a_normalised_scan_for_a_registration_stored_with_formatting(
    self, session: AsyncSession, company: UUID, user: User, scans: list[tuple[str, str]]
  ) -> None:
    await insert_registration(session, company, user.id, participant_identifier="559538-6219")
    assert await resolve_peppol_recipient_company(session, "qvalia", "0007", "5595386219") == str(company)
    # The scan reads the provider's live registrations of the scheme, never a raw equality on the identifier.
    assert scans == [("qvalia", "0007")]

  async def test_returns_none_when_neither_read_matches_and_for_an_empty_identifier_without_querying(
    self, session: AsyncSession, company: UUID, user: User, scans: list[tuple[str, str]]
  ) -> None:
    await insert_registration(session, company, user.id, participant_identifier="556732-1707")
    assert await resolve_peppol_recipient_company(session, "qvalia", "0007", "5595386219") is None
    scans.clear()
    assert await resolve_peppol_recipient_company(session, "qvalia", "0007", "--") is None
    assert scans == []


@pytest.mark.asyncio
class TestArchiveInboundPeppolMessage:
  async def test_archives_a_new_message_with_the_exact_xml_parsed_header_fields_and_the_json_payload(self, session: AsyncSession) -> None:
    transport = Transport()
    result = await archive_inbound_peppol_message(session, transport, message(), log())  # type: ignore[arg-type]

    assert result.created is True
    assert result.document is not None and result.document.document_id == "20267497"
    stored = await inbound_row(session, result.row["id"])
    assert (
      stored.items()
      >= {
        "provider": "qvalia",
        "provider_document_id": DOCUMENT_ID,
        "document_type": "Invoice",
        "document_id": "20267497",
        "issue_date": "2026-08-21",
        "due_date": "2026-09-20",
        "currency": "SEK",
        "payable_amount": 112,
        "sender_scheme": "0007",
        "sender_identifier": "5567321707",
        "sender_name": "Qvalia AB",
        "recipient_scheme": "0007",
        "recipient_identifier": "5595386219",
        "status": "received",
        "xml_payload": FETCHED_XML,
        "xml_sha256": sha256_hex(FETCHED_XML),
        "received_at": "2026-08-21T13:55:00+00:00",
      }.items()
    )
    assert stored["ubl_json"] == QVALIA_MESSAGE
    assert isinstance(stored["processed_at"], str)
    assert transport.fetch_calls == [(DOCUMENT_ID, "Invoice")]

  async def test_returns_the_stored_row_for_a_message_seen_before_without_re_fetching_xml_it_already_holds(
    self, session: AsyncSession, company: UUID, inserts: list[dict[str, Any]]
  ) -> None:
    await insert_inbound(session, QVALIA_MESSAGE, status="converted", company_id=company)
    transport = Transport()
    result = await archive_inbound_peppol_message(session, transport, message(), log())  # type: ignore[arg-type]
    assert result.created is False
    assert result.row["status"] == "converted"
    assert transport.fetch_calls == []
    assert inserts == []

  async def test_fetches_and_stores_the_xml_for_a_message_seen_before_whose_archive_lacks_it_once_the_row_has_rested(
    self, session: AsyncSession, updates: list[dict[str, Any]], inserts: list[dict[str, Any]]
  ) -> None:
    await insert_inbound(session, QVALIA_MESSAGE, xml_payload=None, xml_sha256=None, processed_at="2026-09-10T11:00:00.000Z")
    transport = Transport()
    result = await archive_inbound_peppol_message(session, transport, message(), log(), now=NOW)  # type: ignore[arg-type]
    assert result.created is False
    assert result.row["xml_payload"] == FETCHED_XML
    assert transport.fetch_calls == [(DOCUMENT_ID, "Invoice")]
    assert updates[0] == {"xml_payload": FETCHED_XML, "xml_sha256": sha256_hex(FETCHED_XML), "last_error": None, "processed_at": NOW_ISO}
    assert inserts == []

  async def test_does_not_re_fetch_a_json_only_row_inside_the_backoff_so_a_re_listed_window_costs_nothing(
    self, session: AsyncSession, updates: list[dict[str, Any]]
  ) -> None:
    await insert_inbound(session, QVALIA_MESSAGE, xml_payload=None, xml_sha256=None, processed_at="2026-09-10T11:45:00.000Z")
    transport = Transport()
    result = await archive_inbound_peppol_message(session, transport, message(), log(), now=NOW)  # type: ignore[arg-type]
    assert result.row["xml_payload"] is None
    assert transport.fetch_calls == []
    assert updates == []

  async def test_archives_the_json_even_when_the_xml_fetch_fails_so_nothing_is_lost(self, session: AsyncSession, inserts: list[dict[str, Any]]) -> None:
    transport = Transport(xml=RuntimeError("timeout"))
    result = await archive_inbound_peppol_message(session, transport, message(), log())  # type: ignore[arg-type]
    assert result.created is True
    assert inserts[0]["xml_payload"] is None
    assert inserts[0]["ubl_json"] is QVALIA_MESSAGE
    assert result.row["ubl_json"] == QVALIA_MESSAGE

  async def test_tells_a_deterministic_insert_failure_check_violation_apart_from_a_transient_one(self, session: AsyncSession) -> None:
    await refuse_statement(
      session,
      "peppol_inbound_documents",
      when="INSERT",
      condition="NEW.provider_document_id = 'check'",
      sqlstate="23514",
      message='new row violates check constraint "peppol_inbound_documents_sender_scheme_check"',
    )
    await refuse_statement(
      session, "peppol_inbound_documents", when="INSERT", condition="NEW.provider_document_id = 'conn'", sqlstate="08006", message="connection failure"
    )
    with pytest.raises(PeppolInboundArchiveError) as check:
      await archive_inbound_peppol_message(session, Transport(), message(provider_document_id="check"), log())  # type: ignore[arg-type]
    assert (check.value.deterministic, check.value.code) == (True, "23514")
    with pytest.raises(PeppolInboundArchiveError) as transient:
      await archive_inbound_peppol_message(session, Transport(), message(provider_document_id="conn"), log())  # type: ignore[arg-type]
    assert transient.value.deterministic is False


@pytest.mark.asyncio
class TestProcessInboundPeppolRow:
  async def test_routes_to_the_registered_company_and_delivers_to_the_inbox(
    self, session: AsyncSession, company: UUID, user: User, updates: list[dict[str, Any]]
  ) -> None:
    inbox_item = await insert_inbox_item(session, company, user.id)
    xml_document = str(await insert_document(session, company, user.id, file_name="peppol.xml"))
    deliver = Deliverer(PeppolInboundDeliveryResult(inbox_item_id=inbox_item, xml_document_id=xml_document))
    await registered(session, company, user)
    row = await insert_inbound(session, QVALIA_MESSAGE)

    result = await process_inbound_peppol_row(session, row, DOCUMENT, deliver, log())

    assert result.outcome == "delivered"
    assert len(deliver.calls) == 1
    assert (deliver.calls[0].company_id, deliver.calls[0].document) == (str(company), DOCUMENT)
    assert updates[0].items() >= {"company_id": str(company), "status": "routed", "last_error": None}.items()
    assert updates[1].items() >= {"status": "converted", "inbox_item_id": inbox_item, "xml_document_id": xml_document}.items()
    assert (result.row["status"], result.row["inbox_item_id"], result.row["xml_document_id"]) == ("converted", inbox_item, xml_document)

  async def test_marks_a_document_for_an_unregistered_recipient_as_unrouted_and_never_delivers_it(self, session: AsyncSession) -> None:
    deliver = Deliverer(PeppolInboundDeliveryResult(inbox_item_id=None))
    row = await insert_inbound(session, QVALIA_MESSAGE)
    result = await process_inbound_peppol_row(session, row, DOCUMENT, deliver, log())
    assert result.outcome == "unrouted"
    assert result.row["status"] == "unrouted"
    assert deliver.calls == []

  async def test_holds_a_delivery_the_deliverer_declined_no_inbox_item_the_row_stays_routed_with_the_reason(
    self, session: AsyncSession, company: UUID, updates: list[dict[str, Any]]
  ) -> None:
    deliver = Deliverer(PeppolInboundDeliveryResult(inbox_item_id=None, xml_document_id=None, hold_reason=PEPPOL_INBOUND_AWAITING_XML))
    row = await insert_inbound(session, QVALIA_MESSAGE, company_id=company, status="routed", xml_payload=None, xml_sha256=None)
    result = await process_inbound_peppol_row(session, row, DOCUMENT, deliver, log())
    assert result.outcome == "routed"
    assert len(updates) == 1
    assert updates[0].items() >= {"status": "routed", "last_error": PEPPOL_INBOUND_AWAITING_XML}.items()
    assert "inbox_item_id" not in updates[0]
    assert result.row["inbox_item_id"] is None

  async def test_carries_the_xml_miss_counter_through_routing_and_holding_instead_of_overwriting_it(
    self, session: AsyncSession, company: UUID, user: User, updates: list[dict[str, Any]]
  ) -> None:
    deliver = Deliverer(PeppolInboundDeliveryResult(inbox_item_id=None, xml_document_id=None, hold_reason=PEPPOL_INBOUND_AWAITING_XML))
    missed = await insert_inbound(session, QVALIA_MESSAGE, xml_payload=None, xml_sha256=None, last_error=xml_miss_marker(2))
    await registered(session, company, user)
    result = await process_inbound_peppol_row(session, missed, DOCUMENT, deliver, log())
    assert result.outcome == "routed"
    assert updates[0].items() >= {"company_id": str(company), "status": "routed", "last_error": xml_miss_marker(2)}.items()
    assert updates[1].items() >= {"status": "routed", "last_error": xml_miss_marker(2)}.items()

  async def test_records_a_failed_delivery_with_the_reason_and_leaves_the_row_retryable(
    self, session: AsyncSession, company: UUID, updates: list[dict[str, Any]]
  ) -> None:
    deliver = Deliverer(RuntimeError("storage down"))
    row = await insert_inbound(session, QVALIA_MESSAGE, company_id=company, status="routed")
    result = await process_inbound_peppol_row(session, row, DOCUMENT, deliver, log())
    assert result.outcome == "failed"
    assert updates[0].items() >= {"status": "failed", "last_error": "storage down"}.items()
    assert isinstance(updates[0]["processed_at"], str)

  async def test_is_terminal_for_a_document_that_cannot_be_read_as_ubl_no_retry_can_change_the_payload(
    self, session: AsyncSession, updates: list[dict[str, Any]]
  ) -> None:
    deliver = Deliverer(PeppolInboundDeliveryResult(inbox_item_id=None))
    row = await insert_inbound(session, {})
    result = await process_inbound_peppol_row(session, row, None, deliver, log())
    assert result.outcome == "terminal"
    assert updates[0].items() >= {"status": "failed", "last_error": PEPPOL_INBOUND_UNREADABLE}.items()
    assert deliver.calls == []

  async def test_is_terminal_for_a_document_that_names_no_recipient_endpoint(
    self, session: AsyncSession, updates: list[dict[str, Any]], registration_reads: list[tuple[str, str, str]]
  ) -> None:
    deliver = Deliverer(PeppolInboundDeliveryResult(inbox_item_id=None))
    row = await insert_inbound(session, QVALIA_MESSAGE, recipient_scheme=None, recipient_identifier=None)
    result = await process_inbound_peppol_row(session, row, DOCUMENT, deliver, log())
    assert result.outcome == "terminal"
    assert updates[0].items() >= {"status": "unrouted", "last_error": PEPPOL_INBOUND_RECIPIENT_MISSING}.items()
    assert registration_reads == []

  async def test_skips_rows_that_are_already_converted_ignored_or_terminal(self, session: AsyncSession, company: UUID, updates: list[dict[str, Any]]) -> None:
    deliver = Deliverer(PeppolInboundDeliveryResult(inbox_item_id=None))
    for index, overrides in enumerate(
      [
        {"company_id": company, "status": "converted"},
        {"company_id": company, "status": "ignored"},
        {"status": "unrouted", "last_error": PEPPOL_INBOUND_XML_UNAVAILABLE},
        {"status": "failed", "last_error": PEPPOL_INBOUND_UNREADABLE},
      ]
    ):
      row = await insert_inbound(session, QVALIA_MESSAGE, provider_document_id=f"skip-{index}", **overrides)
      result = await process_inbound_peppol_row(session, row, DOCUMENT, deliver, log())
      assert result.outcome == "skipped"
    assert updates == []
    assert deliver.calls == []


# Minute 30: not the hourly sweep run.
LISTING_NOW = datetime(2026, 9, 10, 12, 30, tzinfo=UTC)
# Minute 5: the first run of the hour, which sweeps.
SWEEP_NOW = datetime(2026, 9, 10, 12, 5, tzinfo=UTC)


def at(document_id: str, received_at: str | None) -> PeppolInboundMessage:
  return message(provider_document_id=document_id, received_at=received_at)


OLDER = at("older", "2026-09-10T10:00:00.000Z")
NEWER = at("newer", "2026-09-10T10:05:00.000Z")


def listing(messages: list[PeppolInboundMessage]) -> Any:
  return lambda options: messages if options.document_type == "Invoice" else []


def lost_page(read: list[PeppolInboundMessage]) -> Callable[[PeppolInboundListOptions], Any]:
  """A consuming invoice listing whose answer never came, and the read documents its plain listing still returns."""

  def answer(options: PeppolInboundListOptions) -> Any:
    if options.document_type != "Invoice":
      return []
    return read if options.include_read else RuntimeError("Could not reach Qvalia")

  return answer


async def cursor_row(session: AsyncSession, received_at: str, document_type: str = "Invoice") -> None:
  """An archived document that sets a document type's listing cursor (the TS's queued cursor read)."""
  await insert_inbound(
    session,
    QVALIA_MESSAGE,
    provider_document_id=f"cursor-{document_type}-{received_at}",
    document_type=document_type,
    status="failed",
    last_error="terminal: cursor",
    received_at=received_at,
  )


@pytest.mark.asyncio
class TestSyncInboundPeppolDocuments:
  async def test_lists_invoices_and_credit_notes_archives_routes_and_delivers_and_counts_the_outcome(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    transport = Transport()
    inbox_item = await insert_inbox_item(session, company, user.id)
    deliver = Deliverer(PeppolInboundDeliveryResult(inbox_item_id=inbox_item, xml_document_id=None))
    await cursor_row(session, "2026-08-20T10:00:00.000Z")
    await registered(session, company, user)

    summary = await sync_inbound_peppol_documents(session, transport, deliver, log(), now=LISTING_NOW)  # type: ignore[arg-type]

    assert len(transport.list_calls) == 2
    assert summary == PeppolInboundSyncResult(pages=2, sweep=False, listed=1, archived=1, duplicates=0, routed=0, unrouted=0, delivered=1, failed=0, terminal=0)

  async def test_passes_one_second_before_the_newest_archived_received_at_per_document_type_as_the_listing_cursor(self, session: AsyncSession) -> None:
    transport = Transport(listing=lambda options: [])
    await cursor_row(session, "2026-08-20T10:00:00.000Z")
    await cursor_row(session, "2026-08-19T10:00:00.000Z")
    await sync_inbound_peppol_documents(session, transport, None, log(), now=LISTING_NOW)  # type: ignore[arg-type]
    # One second back: a same-second sibling listed next run is not skipped; the unique key dedupes the overlap.
    assert transport.list_calls == [
      PeppolInboundListOptions(document_type="Invoice", limit=50, received_after="2026-08-20T09:59:59.000Z"),
      PeppolInboundListOptions(document_type="CreditNote", limit=50),
    ]

  async def test_archives_oldest_first_and_stops_at_an_archive_failure_so_the_cursor_never_passes_an_unarchived_document(
    self, session: AsyncSession, inserts: list[dict[str, Any]]
  ) -> None:
    transport = Transport(listing=listing([NEWER, OLDER]))
    await refuse_statement(
      session, "peppol_inbound_documents", when="INSERT", condition="NEW.provider_document_id = 'older'", sqlstate="08006", message="connection failure"
    )

    summary = await sync_inbound_peppol_documents(session, transport, None, log(), now=LISTING_NOW)  # type: ignore[arg-type]

    assert (summary.listed, summary.archived, summary.failed, summary.terminal) == (2, 0, 1, 0)
    assert len(summary.errors) == 1
    assert summary.errors[0]["providerDocumentId"] == "older"
    assert "connection failure" in summary.errors[0]["reason"]
    # The newer document was never attempted: it is re-listed next run.
    assert [i["provider_document_id"] for i in inserts] == ["older"]
    assert len(transport.fetch_calls) == 1

  async def test_archives_the_rest_of_the_page_past_a_failure_when_the_listing_consumes_it(self, session: AsyncSession, inserts: list[dict[str, Any]]) -> None:
    # Qvalia direct marks the page read.
    transport = Transport(listing=listing([NEWER, OLDER]), consumes=True)
    await refuse_statement(
      session, "peppol_inbound_documents", when="INSERT", condition="NEW.provider_document_id = 'older'", sqlstate="08006", message="connection failure"
    )
    logger, sink = sink_logger()

    summary = await sync_inbound_peppol_documents(session, transport, None, logger, now=LISTING_NOW)  # type: ignore[arg-type]

    assert (summary.listed, summary.archived, summary.failed, summary.unrouted) == (2, 1, 1, 1)
    assert [error["providerDocumentId"] for error in summary.errors] == ["older"]
    assert "connection failure" in summary.errors[0]["reason"]
    assert [i["provider_document_id"] for i in inserts] == ["older", "newer"]
    # Not listed again by the provider: an error, not a warning.
    (record,) = [r for r in sink if r["msg"] == "inbound Peppol document could not be archived; the provider does not list it again"]
    assert record["level"] == "error"
    assert record.items() >= {"documentType": "Invoice", "providerDocumentId": "older"}.items()

  async def test_gives_every_document_of_a_consumed_page_its_row_before_the_first_xml_fetch_or_delivery(
    self, session: AsyncSession, company: UUID, user: User, inserts: list[dict[str, Any]], updates: list[dict[str, Any]]
  ) -> None:
    # Qvalia marks the listed page read and nothing lists read documents again: a run that ends mid-page must have left
    # a row for each of them.
    rows_at_fetch: list[int] = []
    rows_at_delivery: list[int] = []
    rows_at_checkpoint: list[tuple[int, int]] = []
    inbox_item = await insert_inbox_item(session, company, user.id)
    await registered(session, company, user)

    def fetched() -> str:
      rows_at_fetch.append(len(inserts))
      return FETCHED_XML

    def delivered() -> PeppolInboundDeliveryResult:
      rows_at_delivery.append(len(inserts))
      return PeppolInboundDeliveryResult(inbox_item_id=inbox_item, xml_document_id=None)

    async def checkpoint() -> None:
      rows_at_checkpoint.append((len(inserts), len(rows_at_fetch)))

    transport = Transport(listing=lambda o: [NEWER, OLDER] if o.document_type == "Invoice" else [], xml=fetched, consumes=True)
    deliver = Deliverer(delivered)

    summary = await sync_inbound_peppol_documents(session, transport, deliver, log(), now=LISTING_NOW, checkpoint=checkpoint)  # type: ignore[arg-type]

    assert summary == PeppolInboundSyncResult(pages=2, listed=2, archived=2, delivered=2)
    assert [(i["provider_document_id"], i["xml_payload"]) for i in inserts] == [("older", None), ("newer", None)]
    assert rows_at_fetch == [2, 2]
    assert rows_at_delivery == [2, 2]
    # Fortknox's own: the job commits the page's rows before anything is tried on them (the empty credit note page after).
    assert rows_at_checkpoint == [(2, 0), (2, 2)]
    assert updates[0] == {"xml_payload": FETCHED_XML, "xml_sha256": sha256_hex(FETCHED_XML)}
    assert [call.xml for call in deliver.calls] == [FETCHED_XML, FETCHED_XML]

  async def test_gives_a_consuming_listing_the_time_its_function_has_left_less_the_archive_and_re_listing_reserves(
    self, session: AsyncSession, clock: Clock
  ) -> None:
    # A consumed page given up early is handed over and never received: the listing waits for as long as the run can
    # still find it again with the read re-listing (60 s) and archive what that answers (30 s).
    clock.now = 100_000
    transport = Transport(listing=lambda options: [], consumes=True)
    await sync_inbound_peppol_documents(session, transport, None, log(), now=LISTING_NOW, function_ends_at_ms=300_000)  # type: ignore[arg-type]
    assert transport.list_calls == [
      PeppolInboundListOptions(document_type="Invoice", limit=50, timeout_ms=110_000),
      PeppolInboundListOptions(document_type="CreditNote", limit=50, timeout_ms=110_000),
    ]

    # 35 s before the end there is no time to answer in: nothing is listed, so nothing is handed over.
    late = Transport(listing=lambda options: [], consumes=True)
    summary = await sync_inbound_peppol_documents(session, late, None, log(), now=LISTING_NOW, function_ends_at_ms=135_000)  # type: ignore[arg-type]
    assert late.list_calls == []
    assert (summary.pages, summary.out_of_time) == (0, True)

  async def test_lists_read_documents_again_after_a_consuming_listing_failed_and_files_only_what_the_archive_lacks(
    self, session: AsyncSession, company: UUID, user: User, inserts: list[dict[str, Any]]
  ) -> None:
    # The read endpoint marked the page read, but its answer never came. Its plain listing with includeRead still
    # returns those documents.
    transport = Transport(listing=lost_page([at("lost", "2026-09-10T10:05:00.000Z"), at("known", "2026-09-10T10:00:00.000Z")]), consumes=True)
    await insert_inbound(session, QVALIA_MESSAGE, provider_document_id="known", status="converted", company_id=company, received_at="2026-09-10T10:00:00.000Z")
    inbox_item = await insert_inbox_item(session, company, user.id)
    await registered(session, company, user)
    deliver = Deliverer(PeppolInboundDeliveryResult(inbox_item_id=inbox_item, xml_document_id=None))

    summary = await sync_inbound_peppol_documents(session, transport, deliver, log(), now=LISTING_NOW)  # type: ignore[arg-type]

    assert transport.list_calls == [
      PeppolInboundListOptions(document_type="Invoice", limit=50, received_after="2026-09-10T09:59:59.000Z"),
      PeppolInboundListOptions(document_type="Invoice", limit=100, include_read=True),
      PeppolInboundListOptions(document_type="CreditNote", limit=50),
    ]
    assert [i["provider_document_id"] for i in inserts] == ["lost"]
    assert len(deliver.calls) == 1
    assert (summary.relisted, summary.recovered, summary.archived, summary.delivered) == (2, 1, 1, 1)
    # The failed listing is still paged.
    assert summary.errors == [{"providerDocumentId": "list:Invoice", "reason": "Could not reach Qvalia"}]

  async def test_finds_the_page_a_consuming_listing_lost_at_its_limit_in_the_same_run(
    self, session: AsyncSession, clock: Clock, inserts: list[dict[str, Any]]
  ) -> None:
    # The route's numbers: the run starts at 0, starts nothing after 150 s, and its function is stopped at 300 s. The
    # listing starts at 5 s and is given up at its limit; the access point marked the page read anyway.
    clock.now = 5_000

    def answer(options: PeppolInboundListOptions) -> Any:
      if options.document_type != "Invoice":
        return []
      if not options.include_read:
        assert options.timeout_ms is not None
        clock.now += options.timeout_ms
        return RuntimeError("Could not reach Qvalia")
      clock.now += 5_000
      return [at("lost", "2026-09-10T10:05:00.000Z")]

    transport = Transport(listing=answer, consumes=True)
    deliver = Deliverer(None)

    summary = await sync_inbound_peppol_documents(
      session,
      transport,  # type: ignore[arg-type]
      deliver,
      log(),
      now=LISTING_NOW,
      deadline_ms=150_000,
      function_ends_at_ms=300_000,
    )

    assert transport.list_calls == [
      # 300 s, less 5 s gone, less the 30 s archive and 60 s re-listing reserves.
      PeppolInboundListOptions(document_type="Invoice", limit=50, timeout_ms=205_000),
      # At 210 s, past the run's deadline but with a full 60 s before the 30 s reserve.
      PeppolInboundListOptions(document_type="Invoice", limit=100, include_read=True, timeout_ms=60_000),
    ]
    # The lost document has its row; its delivery is left to the reprocessing pass.
    assert [i["provider_document_id"] for i in inserts] == ["lost"]
    assert (summary.relisted, summary.recovered, summary.archived, summary.deferred, summary.out_of_time) == (1, 1, 1, 1, True)
    assert deliver.calls == []
    stored = await inbound_by_document(session, "lost")
    assert stored is not None and stored["processed_at"] == "2026-09-10T11:59:59+00:00"

  async def test_holds_a_document_the_re_listing_finds_from_before_its_delivery_window_and_delivers_a_recent_one(
    self,
    session: AsyncSession,
    company: UUID,
    user: User,
    inserts: list[dict[str, Any]],
    updates: list[dict[str, Any]],
    registration_reads: list[tuple[str, str, str]],
  ) -> None:
    # One lost months ago would otherwise land in the Inkorg as a new item, with a bank match proposed, before anyone
    # had seen it.
    transport = Transport(listing=lost_page([at("recent", "2026-09-09T09:00:00.000Z"), at("old", "2026-08-14T09:00:00.000Z")]), consumes=True)
    inbox_item = await insert_inbox_item(session, company, user.id)
    await registered(session, company, user)
    deliver = Deliverer(PeppolInboundDeliveryResult(inbox_item_id=inbox_item, xml_document_id=None))
    marker = "terminal: held for review, found again by the re-listing (received 2026-08-14)"

    summary = await sync_inbound_peppol_documents(session, transport, deliver, log(), now=LISTING_NOW)  # type: ignore[arg-type]

    assert [(i["provider_document_id"], i.get("last_error")) for i in inserts] == [("old", marker), ("recent", None)]
    assert [call.row["provider_document_id"] for call in deliver.calls] == ["recent"]
    # The held one still has its exact XML archived, and is never routed.
    assert updates[0] == {"xml_payload": FETCHED_XML, "xml_sha256": sha256_hex(FETCHED_XML)}
    assert len(registration_reads) == 1
    held = await inbound_by_document(session, "old")
    assert held is not None
    assert (held["status"], held["last_error"], held["xml_payload"], held["company_id"]) == ("received", marker, FETCHED_XML, None)
    assert (summary.recovered, summary.recovered_held, summary.delivered) == (2, 1, 1)

  async def test_judges_a_recovered_document_without_a_receipt_time_by_its_issue_date_and_holds_one_that_has_neither(
    self, session: AsyncSession, company: UUID, user: User, inserts: list[dict[str, Any]]
  ) -> None:
    # Qvalia's listing carries no receipt time, so a missing one held every recovered document, new ones included.
    def issued(document_id: str, issue_date: str | None) -> PeppolInboundMessage:
      payload = json.loads(json.dumps(QVALIA_MESSAGE))
      if issue_date:
        payload["Invoice"]["cbc:IssueDate"] = [{"_": issue_date}]
      else:
        del payload["Invoice"]["cbc:IssueDate"]
      return message(provider_document_id=document_id, received_at=None, payload=payload)

    transport = Transport(listing=lost_page([issued("recent", "2026-09-08"), issued("old", "2026-08-21"), issued("undated", None)]), consumes=True)
    inbox_item = await insert_inbox_item(session, company, user.id)
    await registered(session, company, user)
    deliver = Deliverer(PeppolInboundDeliveryResult(inbox_item_id=inbox_item, xml_document_id=None))
    logger, sink = sink_logger()

    summary = await sync_inbound_peppol_documents(session, transport, deliver, logger, now=LISTING_NOW)  # type: ignore[arg-type]

    assert [(i["provider_document_id"], i.get("last_error")) for i in inserts] == [
      ("recent", None),
      ("old", "terminal: held for review, found again by the re-listing (issued 2026-08-21, receipt time unknown)"),
      ("undated", "terminal: held for review, found again by the re-listing (no receipt or issue date)"),
    ]
    assert [call.row["provider_document_id"] for call in deliver.calls] == ["recent"]
    assert (summary.recovered, summary.recovered_held, summary.delivered) == (3, 2, 1)
    # The warning says which date it judged by, and never calls an unknown age old.
    warnings = {r["msg"]: r for r in sink if r["level"] == "warn"}
    assert (
      warnings["inbound Peppol document found again by the re-listing was issued more than 14 days ago; held for a person"].items()
      >= {"documentType": "Invoice", "providerDocumentId": "old", "judgedBy": "issued", "date": "2026-08-21"}.items()
    )
    assert (
      warnings["inbound Peppol document found again by the re-listing has no receipt or issue date; held for a person"].items()
      >= {"documentType": "Invoice", "providerDocumentId": "undated", "judgedBy": "unknown", "date": None}.items()
    )

  async def test_lists_read_documents_again_in_the_hourly_sweep_after_a_listing_that_answered_and_warns_when_that_listing_fails(
    self, session: AsyncSession
  ) -> None:
    transport = Transport(
      listing=lambda options: RuntimeError("Qvalia answered 503") if options.include_read and options.document_type == "CreditNote" else [], consumes=True
    )
    logger, sink = sink_logger()

    summary = await sync_inbound_peppol_documents(session, transport, None, logger, now=SWEEP_NOW)  # type: ignore[arg-type]

    assert transport.list_calls == [
      PeppolInboundListOptions(document_type="Invoice", limit=50),
      PeppolInboundListOptions(document_type="Invoice", limit=100, include_read=True),
      PeppolInboundListOptions(document_type="CreditNote", limit=50),
      PeppolInboundListOptions(document_type="CreditNote", limit=100, include_read=True),
    ]
    # The re-listing hands nothing over: its failure is asked again next sweep, not paged.
    assert (summary.sweep, summary.relisted, summary.recovered, summary.errors) == (True, 0, 0, [])
    (record,) = [r for r in sink if r["msg"] == "inbound Peppol re-listing of read documents failed; the next sweep asks again"]
    assert record["level"] == "warn"
    assert record.items() >= {"documentType": "CreditNote", "reason": "Qvalia answered 503"}.items()

  async def test_with_a_deadline_lists_nothing_once_it_has_passed(self, session: AsyncSession, clock: Clock) -> None:
    # A consumed page nobody has time to archive is lost.
    clock.now = 1_000
    transport = Transport(consumes=True)
    summary = await sync_inbound_peppol_documents(session, transport, None, log(), now=NOW, deadline_ms=500)  # type: ignore[arg-type]
    assert transport.list_calls == []
    assert (summary.pages, summary.listed, summary.out_of_time) == (0, 0, True)

  async def test_with_a_deadline_archives_a_consumed_page_it_has_no_time_to_deliver_and_hands_the_rows_to_the_reprocessing_pass(
    self, session: AsyncSession, clock: Clock, inserts: list[dict[str, Any]]
  ) -> None:
    clock.now = 1_000

    def answer(options: PeppolInboundListOptions) -> list[PeppolInboundMessage]:
      # The listing answers after the deadline has passed.
      clock.now = 5_000
      return [NEWER, OLDER]

    transport = Transport(listing=answer, consumes=True)
    deliver = Deliverer(None)

    summary = await sync_inbound_peppol_documents(session, transport, deliver, log(), now=NOW, deadline_ms=2_000)  # type: ignore[arg-type]

    assert (summary.pages, summary.listed, summary.archived, summary.delivered, summary.deferred) == (1, 2, 2, 0, 2)
    assert (summary.out_of_time, summary.errors) == (True, [])
    assert [i["provider_document_id"] for i in inserts] == ["older", "newer"]
    assert transport.fetch_calls == []
    assert deliver.calls == []
    # Stamped as rested (outside the 30 minute backoff), so the next reprocessing pass takes them.
    for document_id in ("older", "newer"):
      stored = await inbound_by_document(session, document_id)
      assert stored is not None and stored["processed_at"] == "2026-09-10T11:29:59+00:00"
    # The credit notes are not listed either.
    assert len(transport.list_calls) == 1

  async def test_with_a_deadline_stops_a_cursor_listing_without_archiving_past_it_so_the_rest_is_listed_again(
    self, session: AsyncSession, clock: Clock, inserts: list[dict[str, Any]]
  ) -> None:
    clock.now = 1_000

    def fetched() -> str:
      clock.now = 5_000
      return FETCHED_XML

    transport = Transport(listing=listing([OLDER, NEWER]), xml=fetched)

    summary = await sync_inbound_peppol_documents(session, transport, None, log(), now=NOW, deadline_ms=2_000)  # type: ignore[arg-type]

    assert (summary.listed, summary.archived, summary.unrouted, summary.deferred, summary.out_of_time, summary.errors) == (2, 1, 1, 1, True, [])
    assert [i["provider_document_id"] for i in inserts] == ["older"]
    assert len(transport.list_calls) == 1

  async def test_records_a_payload_the_archive_can_never_hold_as_a_terminal_stub_and_moves_on_to_the_newer_document(
    self, session: AsyncSession, inserts: list[dict[str, Any]]
  ) -> None:
    transport = Transport(listing=listing([OLDER, NEWER]))
    await refuse_statement(
      session,
      "peppol_inbound_documents",
      when="INSERT",
      condition="NEW.provider_document_id = 'older' AND NEW.status = 'received'",
      sqlstate="23514",
      message='new row for relation "peppol_inbound_documents" violates check constraint "peppol_inbound_documents_sender_scheme_check"',
    )

    summary = await sync_inbound_peppol_documents(session, transport, None, log(), now=NOW)  # type: ignore[arg-type]

    stub = await inbound_by_document(session, "older")
    assert stub is not None
    assert (summary.listed, summary.archived, summary.failed, summary.unrouted, summary.terminal, summary.errors) == (2, 1, 0, 1, 1, [])
    assert summary.terminal_documents == [PeppolInboundTerminalDocument(stub["id"], "older", stub["last_error"])]
    stub_insert = inserts[1]
    assert (
      stub_insert.items()
      >= {
        "provider": "qvalia",
        "provider_document_id": "older",
        "document_type": "Invoice",
        "status": "failed",
        "ubl_json": {},
        "received_at": "2026-09-10T10:00:00.000Z",
        "processed_at": NOW_ISO,
      }.items()
    )
    assert stub_insert["last_error"].startswith("terminal: payload unarchivable: Failed to archive inbound Peppol document: new row")
    assert len(stub_insert["last_error"]) <= len(PEPPOL_INBOUND_UNARCHIVABLE_PREFIX) + 200
    assert inserts[2]["provider_document_id"] == "newer"

  async def test_archives_a_same_second_batch_completely_in_listing_order(self, session: AsyncSession, inserts: list[dict[str, Any]]) -> None:
    a = at("same-a", "2026-09-10T10:00:01.000Z")
    b = at("same-b", "2026-09-10T10:00:01.000Z")
    transport = Transport(listing=listing([a, b]))
    summary = await sync_inbound_peppol_documents(session, transport, None, log(), now=LISTING_NOW)  # type: ignore[arg-type]
    assert (summary.listed, summary.archived, summary.unrouted, summary.failed, summary.errors) == (2, 2, 2, 0, [])
    assert [i["provider_document_id"] for i in inserts] == ["same-a", "same-b"]

  async def test_counts_a_document_that_is_terminal_on_first_sight_and_keeps_going(self, session: AsyncSession) -> None:
    unreadable = message(provider_document_id="older", received_at="2026-09-10T10:00:00.000Z", payload={})
    transport = Transport(listing=listing([unreadable]))
    summary = await sync_inbound_peppol_documents(session, transport, None, log(), now=LISTING_NOW)  # type: ignore[arg-type]
    stored = await inbound_by_document(session, "older")
    assert stored is not None
    assert (summary.listed, summary.archived, summary.terminal, summary.failed, summary.errors) == (1, 1, 1, 0, [])
    assert summary.terminal_documents == [PeppolInboundTerminalDocument(stored["id"], "older", PEPPOL_INBOUND_UNREADABLE)]

  async def test_keeps_going_when_the_provider_listing_fails_for_one_document_type(self, session: AsyncSession) -> None:
    answers = [RuntimeError("Qvalia answered 503"), []]
    transport = Transport(listing=lambda options: answers.pop(0))
    summary = await sync_inbound_peppol_documents(session, transport, None, log(), now=LISTING_NOW)  # type: ignore[arg-type]
    assert summary.errors == [{"providerDocumentId": "list:Invoice", "reason": "Qvalia answered 503"}]
    assert len(transport.list_calls) == 2

  async def test_is_a_no_op_for_a_send_only_transport(self, session: AsyncSession) -> None:
    summary = await sync_inbound_peppol_documents(session, Transport(lists=False), None, log(), now=LISTING_NOW)  # type: ignore[arg-type]
    assert summary.listed == 0


@pytest.mark.asyncio
class TestSyncPagingAndTheHourlySweep:
  @staticmethod
  async def held(session: AsyncSession, company: UUID, document_id: str) -> None:
    """A document the archive already holds, converted: one read, nothing else."""
    await insert_inbound(session, QVALIA_MESSAGE, provider_document_id=document_id, status="converted", company_id=company)

  async def test_follows_a_full_page_with_the_next_one_from_one_second_before_the_newest_document_it_listed(self, session: AsyncSession, company: UUID) -> None:
    transport = Transport(
      listing=paged_listing([[at("b", "2026-09-10T10:02:00.000Z"), at("a", "2026-09-10T10:01:00.000Z")], [at("c", "2026-09-10T10:03:00.000Z")]])
    )
    await cursor_row(session, "2026-09-10T09:00:00.000Z")
    for document_id in ("a", "b", "c"):
      await self.held(session, company, document_id)

    summary = await sync_inbound_peppol_documents(session, transport, None, log(), limit=2, now=LISTING_NOW)  # type: ignore[arg-type]

    assert transport.invoice_calls() == [
      PeppolInboundListOptions(document_type="Invoice", limit=2, received_after="2026-09-10T08:59:59.000Z"),
      PeppolInboundListOptions(document_type="Invoice", limit=2, received_after="2026-09-10T10:01:59.000Z"),
    ]
    assert (summary.pages, summary.sweep, summary.listed, summary.duplicates, summary.failed, summary.errors) == (3, False, 3, 3, 0, [])

  async def test_stops_at_the_page_cap_and_leaves_the_rest_to_the_next_run(self, session: AsyncSession, company: UUID) -> None:
    pages = [[at(f"doc-{i}", f"2026-09-10T10:{i:02d}:00.000Z")] for i in range(12)]
    transport = Transport(listing=paged_listing(pages))
    for i in range(PEPPOL_INBOUND_MAX_PAGES):
      await self.held(session, company, f"doc-{i}")

    summary = await sync_inbound_peppol_documents(session, transport, None, log(), limit=1, now=LISTING_NOW)  # type: ignore[arg-type]

    assert len(transport.invoice_calls()) == PEPPOL_INBOUND_MAX_PAGES
    assert (summary.pages, summary.listed, summary.errors) == (PEPPOL_INBOUND_MAX_PAGES + 1, PEPPOL_INBOUND_MAX_PAGES, [])

  async def test_stops_when_a_full_page_does_not_move_the_cursor_as_from_a_service_that_answers_newest_first_and_ignores_it(
    self, session: AsyncSession, company: UUID
  ) -> None:
    logger, sink = sink_logger()
    same_page = [at("newest", "2026-09-10T10:05:00.000Z"), at("older", "2026-09-10T10:04:00.000Z")]
    transport = Transport(listing=paged_listing([same_page]))
    await cursor_row(session, "2026-09-10T09:00:00.000Z")
    await self.held(session, company, "older")
    await self.held(session, company, "newest")

    summary = await sync_inbound_peppol_documents(session, transport, None, logger, limit=2, now=LISTING_NOW)  # type: ignore[arg-type]

    assert [options.received_after for options in transport.invoice_calls()] == ["2026-09-10T08:59:59.000Z", "2026-09-10T10:04:59.000Z"]
    assert (summary.pages, summary.listed, summary.duplicates, summary.errors) == (3, 4, 4, [])
    warned = [r for r in sink if r["msg"] == "inbound Peppol listing returned a full page that does not move the cursor; the rest is listed next run"]
    assert len(warned) == 1
    assert (warned[0]["documentType"], warned[0]["page"]) == ("Invoice", 2)

  async def test_does_not_ask_for_the_next_page_after_an_archive_failure_so_the_cursor_never_passes_an_unarchived_document(self, session: AsyncSession) -> None:
    transport = Transport(listing=paged_listing([[at("a", "2026-09-10T10:01:00.000Z"), at("b", "2026-09-10T10:02:00.000Z")]]))
    await refuse_statement(
      session, "peppol_inbound_documents", when="INSERT", condition="NEW.provider_document_id = 'a'", sqlstate="08006", message="connection failure"
    )

    summary = await sync_inbound_peppol_documents(session, transport, None, log(), limit=2, now=LISTING_NOW)  # type: ignore[arg-type]

    assert len(transport.invoice_calls()) == 1
    assert (summary.pages, summary.listed, summary.failed) == (2, 2, 1)
    assert [(e["providerDocumentId"], "connection failure" in e["reason"]) for e in summary.errors] == [("a", True)]

  async def test_sweeps_the_last_seven_days_in_the_first_run_of_each_hour_never_starting_later_than_the_archive_cursor(self, session: AsyncSession) -> None:
    transport = Transport(listing=lambda options: [])
    await cursor_row(session, "2026-09-10T11:00:00.000Z")  # invoice cursor: inside the week
    await cursor_row(session, "2026-08-01T10:00:00.000Z", "CreditNote")  # credit note cursor: older than the week

    summary = await sync_inbound_peppol_documents(session, transport, None, log(), now=SWEEP_NOW)  # type: ignore[arg-type]

    assert transport.list_calls == [
      PeppolInboundListOptions(document_type="Invoice", limit=50, received_after="2026-09-03T12:05:00.000Z"),
      PeppolInboundListOptions(document_type="CreditNote", limit=50, received_after="2026-08-01T09:59:59.000Z"),
    ]
    assert (summary.sweep, summary.pages) == (True, 2)

  async def test_lists_everything_in_a_sweep_over_an_empty_archive_and_from_the_archive_cursor_in_the_other_runs(self, session: AsyncSession) -> None:
    sweeping = Transport(listing=lambda options: [])
    await sync_inbound_peppol_documents(session, sweeping, None, log(), now=SWEEP_NOW)  # type: ignore[arg-type]
    assert sweeping.list_calls[0] == PeppolInboundListOptions(document_type="Invoice", limit=50)

    ordinary = Transport(listing=lambda options: [])
    await cursor_row(session, "2026-09-10T11:00:00.000Z")
    summary = await sync_inbound_peppol_documents(session, ordinary, None, log(), now=LISTING_NOW)  # type: ignore[arg-type]
    assert ordinary.list_calls[0] == PeppolInboundListOptions(document_type="Invoice", limit=50, received_after="2026-09-10T10:59:59.000Z")
    assert summary.sweep is False

  async def test_pages_through_the_sweep_window_the_same_way(self, session: AsyncSession, company: UUID) -> None:
    transport = Transport(listing=paged_listing([[at("x", "2026-09-05T10:00:00.000Z")], []]))
    await cursor_row(session, "2026-09-10T11:00:00.000Z")
    await self.held(session, company, "x")

    await sync_inbound_peppol_documents(session, transport, None, log(), limit=1, now=SWEEP_NOW)  # type: ignore[arg-type]

    assert [options.received_after for options in transport.invoice_calls()] == ["2026-09-03T12:05:00.000Z", "2026-09-05T09:59:59.000Z"]


class TestSweepRun:
  def test_makes_the_first_run_of_each_hour_the_sweep_run(self) -> None:
    assert is_peppol_inbound_sweep_run(datetime(2026, 9, 10, 12, 0, tzinfo=UTC)) is True
    assert is_peppol_inbound_sweep_run(datetime(2026, 9, 10, 12, 9, 59, 999000, tzinfo=UTC)) is True
    assert is_peppol_inbound_sweep_run(datetime(2026, 9, 10, 12, 10, tzinfo=UTC)) is False
    assert is_peppol_inbound_sweep_run(datetime(2026, 9, 10, 12, 50, tzinfo=UTC)) is False


EMPTY = PeppolInboundReprocessResult()


def pending_reads(monkeypatch: pytest.MonkeyPatch) -> list[tuple[tuple[str, ...], str, int, list[str]]]:
  """The candidate reads of a pass: statuses, cutoff, limit and the documents each returned."""
  recorded: list[tuple[tuple[str, ...], str, int, list[str]]] = []
  real = peppol_inbound._pending_rows

  async def spy(session: AsyncSession, provider: str, statuses: Any, cutoff: str, limit: int) -> list[dict[str, Any]]:
    rows = await real(session, provider, statuses, cutoff, limit)
    recorded.append((statuses, cutoff, limit, [row["provider_document_id"] for row in rows]))
    return rows

  monkeypatch.setattr(peppol_inbound, "_pending_rows", spy)
  return recorded


def reprocessed(**counts: Any) -> PeppolInboundReprocessResult:
  return PeppolInboundReprocessResult(**counts)


@pytest.mark.asyncio
class TestReprocessInboundPeppolDocuments:
  async def test_selects_pending_rows_of_this_provider_outside_the_backoff_terminal_rows_excluded_least_recently_processed_first(
    self, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # Nothing here is a candidate: inside the backoff, another provider, terminal, already converted.
    await insert_inbound(session, QVALIA_MESSAGE, provider_document_id="resting", processed_at="2026-09-10T11:45:00.000Z")
    await insert_inbound(session, QVALIA_MESSAGE, provider_document_id="other", provider="storecove", processed_at="2026-09-10T09:00:00.000Z")
    await insert_inbound(
      session, QVALIA_MESSAGE, provider_document_id="terminal", status="failed", last_error=PEPPOL_INBOUND_UNREADABLE, processed_at="2026-09-10T09:00:00.000Z"
    )
    await insert_inbound(session, QVALIA_MESSAGE, provider_document_id="done", status="converted", company_id=company, processed_at="2026-09-10T09:00:00.000Z")
    transport = Transport()
    result = await reprocess_inbound_peppol_documents(session, transport, None, log(), now=NOW)  # type: ignore[arg-type]
    assert result == EMPTY

    # The cutoff is half an hour back, the order least recently processed first, the default limit 25.
    for document_id, processed_at in (("b", "2026-09-10T11:29:00.000Z"), ("a", "2026-09-10T08:00:00.000Z"), ("edge", "2026-09-10T11:30:00.000Z")):
      await insert_inbound(session, QVALIA_MESSAGE, provider_document_id=document_id, status="unrouted", processed_at=processed_at)
    await insert_inbound(session, QVALIA_MESSAGE, provider_document_id="new", status="received", processed_at="2026-09-10T11:28:00.000Z")
    reads = pending_reads(monkeypatch)
    await reprocess_inbound_peppol_documents(session, transport, None, log(), now=NOW, deadline_ms=0)  # type: ignore[arg-type]
    assert reads == [
      (("received",), "2026-09-10T11:30:00.000Z", 25, ["new"]),
      (("routed", "unrouted", "failed"), "2026-09-10T11:30:00.000Z", 24, ["a", "b"]),
    ]

  async def test_fetches_the_xml_of_a_held_document_and_does_nothing_else_with_it(
    self, session: AsyncSession, updates: list[dict[str, Any]], registration_reads: list[tuple[str, str, str]]
  ) -> None:
    # Held after the re-listing's deadline, it had no XML, and every pass skips terminal rows: the archive would never
    # hold the e-invoice as received.
    held = await insert_inbound(
      session,
      QVALIA_MESSAGE,
      provider_document_id="pd-held",
      xml_payload=None,
      xml_sha256=None,
      last_error="terminal: held for review, found again by the re-listing (issued 2026-08-21, receipt time unknown)",
      processed_at="2026-09-10T09:00:00.000Z",
    )
    # Inside the backoff, or terminal for another reason: not asked for.
    await insert_inbound(
      session, QVALIA_MESSAGE, provider_document_id="resting", xml_payload=None, xml_sha256=None, last_error=held["last_error"], processed_at=NOW_ISO
    )
    await insert_inbound(
      session,
      QVALIA_MESSAGE,
      provider_document_id="gone",
      xml_payload=None,
      xml_sha256=None,
      last_error=PEPPOL_INBOUND_XML_UNAVAILABLE,
      processed_at="2026-09-10T09:00:00.000Z",
    )
    transport = Transport()
    deliver = Deliverer(None)

    result = await reprocess_inbound_peppol_documents(session, transport, deliver, log(), now=NOW)  # type: ignore[arg-type]

    assert result == reprocessed(held_xml_fetched=1)
    assert transport.fetch_calls == [("pd-held", "Invoice")]
    assert updates == [{"processed_at": NOW_ISO}, {"xml_payload": FETCHED_XML, "xml_sha256": sha256_hex(FETCHED_XML)}]
    assert (await inbound_row(session, held["id"]))["last_error"] == held["last_error"]
    assert deliver.calls == []
    assert registration_reads == []

  async def test_takes_rows_still_received_before_the_rest_so_a_new_document_never_waits_behind_rows_that_cannot_finish(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # One queue by processed_at put a received row behind every unrouted document nobody registers for, 25 per run.
    await insert_inbound(session, QVALIA_MESSAGE, provider_document_id="pd-old", status="unrouted", processed_at="2026-08-01T00:00:00.000Z")
    await insert_inbound(session, QVALIA_MESSAGE, provider_document_id="pd-new", processed_at="2026-09-10T11:00:00.000Z")
    reads = pending_reads(monkeypatch)
    result = await reprocess_inbound_peppol_documents(session, Transport(), None, log(), now=NOW, limit=2, deadline_ms=0)  # type: ignore[arg-type]
    assert (result.candidates, result.deferred) == (2, 2)
    assert [(limit, documents) for _, _, limit, documents in reads] == [(2, ["pd-new"]), (1, ["pd-old"])]

    # A full page of received rows asks for nothing else.
    await insert_inbound(session, QVALIA_MESSAGE, provider_document_id="pd-new-2", processed_at="2026-09-10T11:01:00.000Z")
    reads.clear()
    await reprocess_inbound_peppol_documents(session, Transport(), None, log(), now=NOW, limit=2, deadline_ms=0)  # type: ignore[arg-type]
    assert [statuses for statuses, *_ in reads] == [("received",)]

  async def test_leaves_an_already_terminal_row_alone_and_does_not_count_it_as_newly_terminal(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, updates: list[dict[str, Any]]
  ) -> None:
    terminal = await insert_inbound(session, QVALIA_MESSAGE, status="unrouted", xml_payload=None, xml_sha256=None, last_error=PEPPOL_INBOUND_XML_UNAVAILABLE)

    async def pending(session: AsyncSession, provider: str, statuses: tuple[str, ...], cutoff: str, limit: int) -> list[dict[str, Any]]:
      return [terminal] if "unrouted" in statuses else []

    monkeypatch.setattr(peppol_inbound, "_pending_rows", pending)
    transport = Transport()
    result = await reprocess_inbound_peppol_documents(session, transport, None, log(), now=NOW)  # type: ignore[arg-type]
    assert result == reprocessed(candidates=1)
    assert updates == []
    assert transport.fetch_calls == []

  async def test_fetches_the_missing_xml_stores_payload_and_hash_clears_the_miss_counter_and_files_the_held_document(
    self, session: AsyncSession, company: UUID, user: User, updates: list[dict[str, Any]]
  ) -> None:
    transport = Transport()
    inbox_item = await insert_inbox_item(session, company, user.id)
    xml_document = str(await insert_document(session, company, user.id, file_name="peppol.xml"))
    deliver = Deliverer(PeppolInboundDeliveryResult(inbox_item_id=inbox_item, xml_document_id=xml_document))
    held = await insert_inbound(
      session,
      QVALIA_MESSAGE,
      company_id=company,
      status="routed",
      xml_payload=None,
      xml_sha256=None,
      last_error=xml_miss_marker(2),
      processed_at="2026-09-10T10:00:00.000Z",
    )

    result = await reprocess_inbound_peppol_documents(session, transport, deliver, log(), now=NOW)  # type: ignore[arg-type]

    assert result == reprocessed(candidates=1, xml_fetched=1, delivered=1)
    assert transport.fetch_calls == [(held["provider_document_id"], "Invoice")]
    assert updates[0] == {"processed_at": NOW_ISO}
    assert updates[1] == {"xml_payload": FETCHED_XML, "xml_sha256": sha256_hex(FETCHED_XML), "last_error": None, "processed_at": NOW_ISO}
    assert updates[2].items() >= {"status": "converted", "inbox_item_id": inbox_item, "xml_document_id": xml_document, "last_error": None}.items()
    assert (deliver.calls[0].company_id, deliver.calls[0].xml) == (str(company), FETCHED_XML)

  async def test_counts_a_null_xml_answer_as_a_miss_twice_keeps_the_row_retryable_and_goes_terminal_once_on_the_third(
    self, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch, updates: list[dict[str, Any]]
  ) -> None:
    transport = Transport(xml=None)
    deliver = Deliverer(PeppolInboundDeliveryResult(inbox_item_id=None, xml_document_id=None, hold_reason=PEPPOL_INBOUND_AWAITING_XML))
    pending = await insert_inbound(
      session, QVALIA_MESSAGE, company_id=company, status="routed", xml_payload=None, xml_sha256=None, processed_at="2026-09-10T11:00:00.000Z"
    )

    async def rest() -> None:
      # The TS's queued candidates list returned the row on every pass; here it has to have rested past the backoff
      # (the hold stamps processed_at with the wall clock).
      await session.execute(
        text("UPDATE peppol_inbound_documents SET processed_at = '2026-09-10T11:00:00Z' WHERE id = CAST(:id AS uuid)"), {"id": pending["id"]}
      )

    for miss in (1, 2):
      updates.clear()
      await rest()
      result = await reprocess_inbound_peppol_documents(session, transport, deliver, log(), now=NOW)  # type: ignore[arg-type]
      assert result == reprocessed(candidates=1, xml_missed=1, held=1), f"miss {miss}"
      assert updates[1] == {"last_error": xml_miss_marker(miss), "processed_at": NOW_ISO}
      assert updates[2].items() >= {"status": "routed", "last_error": xml_miss_marker(miss)}.items()

    updates.clear()
    await rest()
    third = await reprocess_inbound_peppol_documents(session, transport, deliver, log(), now=NOW)  # type: ignore[arg-type]
    assert third == reprocessed(
      candidates=1,
      terminal=1,
      terminal_documents=[PeppolInboundTerminalDocument(pending["id"], pending["provider_document_id"], PEPPOL_INBOUND_XML_UNAVAILABLE)],
    )
    assert updates[1] == {"last_error": PEPPOL_INBOUND_XML_UNAVAILABLE, "processed_at": NOW_ISO}
    assert len(updates) == 2
    assert len(transport.fetch_calls) == 3

    # A later pass that still sees the row (defensive: the query excludes it) leaves it alone.
    terminal_row = await inbound_row(session, pending["id"])
    await rest()
    assert await peppol_inbound._pending_rows(session, "qvalia", ("routed", "unrouted", "failed"), "2026-09-10T11:30:00.000Z", 25) == []

    async def still_listed(session: AsyncSession, provider: str, statuses: tuple[str, ...], cutoff: str, limit: int) -> list[dict[str, Any]]:
      return [terminal_row] if "routed" in statuses else []

    monkeypatch.setattr(peppol_inbound, "_pending_rows", still_listed)
    updates.clear()
    fourth = await reprocess_inbound_peppol_documents(session, transport, deliver, log(), now=NOW)  # type: ignore[arg-type]
    assert fourth == reprocessed(candidates=1)
    assert len(transport.fetch_calls) == 3
    assert updates == []

  async def test_counts_a_transport_error_as_retried_not_as_an_error_and_still_re_runs_routing(
    self, session: AsyncSession, updates: list[dict[str, Any]], registration_reads: list[tuple[str, str, str]]
  ) -> None:
    transport = Transport(xml=RuntimeError("timeout"))
    await insert_inbound(session, QVALIA_MESSAGE, status="unrouted", xml_payload=None, xml_sha256=None, processed_at="2026-09-10T09:00:00.000Z")

    result = await reprocess_inbound_peppol_documents(session, transport, Deliverer(None), log(), now=NOW)  # type: ignore[arg-type]

    assert result == reprocessed(candidates=1, retried=1)
    assert not any(isinstance(u.get("last_error"), str) and u["last_error"].startswith("terminal:") for u in updates)
    assert registration_reads != []

  async def test_routes_an_unrouted_document_once_its_registration_appears_and_delivers_it(
    self, session: AsyncSession, company: UUID, user: User, updates: list[dict[str, Any]]
  ) -> None:
    transport = Transport()
    inbox_item = await insert_inbox_item(session, company, user.id)
    deliver = Deliverer(PeppolInboundDeliveryResult(inbox_item_id=inbox_item, xml_document_id=None))
    await insert_inbound(session, QVALIA_MESSAGE, status="unrouted", recipient_identifier="5595386219", processed_at="2026-09-01T00:00:00.000Z")
    await registered(session, company, user)  # the company registered since

    result = await reprocess_inbound_peppol_documents(session, transport, deliver, log(), now=NOW)  # type: ignore[arg-type]

    assert result == reprocessed(candidates=1, routed=1, delivered=1)
    assert transport.fetch_calls == []
    assert updates[1].items() >= {"company_id": str(company), "status": "routed"}.items()
    assert (deliver.calls[0].company_id, deliver.calls[0].xml) == (str(company), "<Invoice/>")

  async def test_counts_a_document_held_for_a_missing_owner_member_without_paging(
    self, session: AsyncSession, company: UUID, updates: list[dict[str, Any]]
  ) -> None:
    deliver = Deliverer(PeppolInboundDeliveryResult(inbox_item_id=None, xml_document_id=None, hold_reason=PEPPOL_INBOUND_AWAITING_OWNER))
    await insert_inbound(session, QVALIA_MESSAGE, company_id=company, status="routed", processed_at="2026-09-10T09:00:00.000Z")
    result = await reprocess_inbound_peppol_documents(session, Transport(), deliver, log(), now=NOW)  # type: ignore[arg-type]
    assert result == reprocessed(candidates=1, held=1)
    assert updates[1].items() >= {"status": "routed", "last_error": PEPPOL_INBOUND_AWAITING_OWNER}.items()

  async def test_reports_a_failed_delivery_as_an_error_carrying_the_row_id_and_a_terminal_parse_as_terminal(self, session: AsyncSession, company: UUID) -> None:
    deliver = Deliverer(RuntimeError("storage down"))
    failed = await insert_inbound(
      session, QVALIA_MESSAGE, company_id=company, status="failed", last_error="storage down", processed_at="2026-09-10T09:00:00.000Z"
    )
    unreadable = await insert_inbound(session, {}, provider_document_id="pd-9", processed_at="2026-09-10T09:30:00.000Z")

    result = await reprocess_inbound_peppol_documents(session, Transport(), deliver, log(), now=NOW)  # type: ignore[arg-type]

    assert result.errors == [{"id": failed["id"], "providerDocumentId": failed["provider_document_id"], "reason": "storage down"}]
    assert result.terminal == 1
    assert result.terminal_documents == [PeppolInboundTerminalDocument(unreadable["id"], "pd-9", PEPPOL_INBOUND_UNREADABLE)]
    assert result.delivered == 0

  async def test_stops_at_its_deadline_and_leaves_the_rest_unstamped_so_they_head_the_next_pass(
    self, session: AsyncSession, company: UUID, updates: list[dict[str, Any]]
  ) -> None:
    deliver = Deliverer(None)
    for document_id in ("pd-a", "pd-b"):
      await insert_inbound(
        session, QVALIA_MESSAGE, provider_document_id=document_id, company_id=company, status="failed", processed_at="2026-09-10T09:00:00.000Z"
      )
    result = await reprocess_inbound_peppol_documents(session, Transport(), deliver, log(), now=NOW, deadline_ms=0)  # type: ignore[arg-type]
    assert result == reprocessed(candidates=2, deferred=2)
    assert updates == []
    assert deliver.calls == []

  async def test_bounds_the_pass_by_the_limit_and_keeps_going_past_a_row_that_throws(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    inbox_item = await insert_inbox_item(session, company, user.id)
    deliver = Deliverer(PeppolInboundDeliveryResult(inbox_item_id=inbox_item, xml_document_id=None))
    first = await insert_inbound(
      session, QVALIA_MESSAGE, provider_document_id="pd-a", company_id=company, status="failed", processed_at="2026-09-10T08:00:00.000Z"
    )
    await insert_inbound(session, QVALIA_MESSAGE, provider_document_id="pd-b", company_id=company, status="failed", processed_at="2026-09-10T09:00:00.000Z")
    await insert_inbound(session, QVALIA_MESSAGE, provider_document_id="pd-c", company_id=company, status="failed", processed_at="2026-09-10T10:00:00.000Z")
    await refuse_statement(
      session, "peppol_inbound_documents", when="UPDATE", condition=f"NEW.id = '{first['id']}'", sqlstate="08006", message="connection reset"
    )
    reads = pending_reads(monkeypatch)

    result = await reprocess_inbound_peppol_documents(session, Transport(), deliver, log(), now=NOW, limit=2)  # type: ignore[arg-type]

    assert [limit for _, _, limit, _ in reads] == [2, 2]
    assert result.candidates == 2
    assert result.delivered == 1
    assert len(result.errors) == 1
    assert (result.errors[0]["id"], result.errors[0]["providerDocumentId"]) == (first["id"], "pd-a")
    assert "connection reset" in result.errors[0]["reason"]


@pytest.mark.asyncio
class TestInboundDocumentsTenancy:
  """The SELECT policy `view own-company peppol inbound documents`: a member reads only their company's archived
  documents; one routed to another company, and one routed to nobody yet, stay invisible (the crons read the archive
  across companies through `text()` SQL, as Accounted's service role did)."""

  async def test_a_member_sees_only_their_companys_inbound_documents(self, session: AsyncSession, company: UUID, user: User) -> None:
    other_owner = await insert_user(session)
    other = await insert_company(session, other_owner)
    await insert_company_member(session, other, other_owner)
    mine = await insert_inbound(session, QVALIA_MESSAGE, provider_document_id="mine", company_id=company, status="routed")
    await insert_inbound(session, QVALIA_MESSAGE, provider_document_id="theirs", company_id=other, status="routed")
    await insert_inbound(session, QVALIA_MESSAGE, provider_document_id="unrouted", status="unrouted")

    async with company_scope(session, user.id, company):
      visible = (await session.execute(select(PeppolInboundDocument.id))).scalars().all()
    assert [str(row_id) for row_id in visible] == [mine["id"]]

    async with company_scope(session, other_owner, company):
      assert (await session.execute(select(PeppolInboundDocument.id))).scalars().all() == []
