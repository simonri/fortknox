"""Port of src/extensions/general/invoice-inbox/lib/__tests__/route-from-arkiv.test.ts (57 cases), purchasing.api.03 and
purchasing.delta.07.

The TS queued Supabase answers and asserted the update payloads and filters it saw. Here the document and its inbox
items are rows, and each case asserts what the rows hold afterwards (and what Underlag shows for them, through
resolve_inbox_kind). The queued `{ data: [] }` of a guarded write that matched nothing is a row booked between the
read and the write, injected at the write; a refused write is a BEFORE trigger raising. ARKIV_COMPANY_IDS names the
real companies of the case ('co-1' is the test user's company).
"""

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.agent import service as agent_service
from api.documents import repository as document_repository
from api.documents.inbox_kind import resolve_inbox_kind
from api.models.user import User
from api.settings import settings
from api.supplier_invoices import route_from_arkiv
from api.supplier_invoices.route_from_arkiv import (
  inbox_saw_a_bill,
  put_in_underlag_by_a_person,
  requeue_hidden_routed_items,
  route_classified_document,
  route_stale_queue_items,
)
from api.tests.banking.conftest import insert_document, insert_inbox_item, insert_transaction, refuse, replica
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

READ_AS_INVOICE = {"documentKind": "supplier_invoice", "totals": {"subtotal": 80, "vatAmount": 20, "total": 100}}
HASH = "b" * 64
ROUTED_AT = datetime(2026, 9, 16, 5, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _section(monkeypatch: pytest.MonkeyPatch, company: UUID) -> None:
  # co-1 sees the Dokument section unless a case says otherwise.
  monkeypatch.setattr(settings, "ARKIV_COMPANY_IDS", str(company))


@pytest_asyncio.fixture
async def other(session: AsyncSession, user: User) -> UUID:
  """co-2: a second company of the same user."""
  return await make_company(session, user, name="Andra AB", active=False)


async def doc(
  session: AsyncSession,
  company: UUID,
  user: User,
  *,
  extracted: Any = None,
  journal_entry_id: UUID | None = None,
  created_at: datetime | None = None,
  doc_type: str | None = None,
  admission: str | None = None,
  extraction_model: str | None = None,
  upload_source: str | None = None,
  sha256_hash: str | None = None,
) -> str:
  """A document_attachments row with the given reading. Its content is its own unless `sha256_hash` says whose copy it
  is."""
  async with replica(session):
    document_id = await insert_document(session, company, user.id, journal_entry_id=journal_entry_id)
    await session.execute(
      text("""
        UPDATE document_attachments
           SET extracted_data = CAST(:x AS jsonb), created_at = COALESCE(:at, created_at), doc_type = :t, admission_state = COALESCE(:a, admission_state),
               extraction_model = :m, upload_source = :u, sha256_hash = :h
         WHERE id = :id
      """),
      {
        "x": json.dumps(extracted) if extracted is not None else None,
        "at": created_at,
        "t": doc_type,
        "a": admission,
        "m": extraction_model,
        "u": upload_source,
        "h": sha256_hash or document_id.hex * 2,
        "id": document_id,
      },
    )
  return str(document_id)


async def item(session: AsyncSession, company: UUID, user: User, document_id: str, **columns: Any) -> str:
  for column in ("extracted_data", "channel_context"):
    if columns.get(column) is not None:
      columns[column] = json.dumps(columns[column])
  async with replica(session):
    # The TS's row names no source; the column's default ('upload') would make it a person's own upload.
    return str(await insert_inbox_item(session, company, user.id, document_id=UUID(document_id), **{"source": "email", **columns}))


async def item_row(session: AsyncSession, item_id: str) -> dict[str, Any]:
  return dict((await session.execute(text("SELECT * FROM invoice_inbox_items WHERE id = CAST(:id AS uuid)"), {"id": item_id})).mappings().one())


async def items_of(session: AsyncSession, document_id: str) -> list[dict[str, Any]]:
  rows = await session.execute(text("SELECT * FROM invoice_inbox_items WHERE document_id = CAST(:d AS uuid) ORDER BY created_at"), {"d": document_id})
  return [dict(r) for r in rows.mappings().all()]


def shown(row: dict[str, Any]) -> Any:
  """What Underlag shows for the item."""
  return resolve_inbox_kind({"kind_hint": row["kind_hint"], "extracted_data": row["extracted_data"]})


async def classified(
  session: AsyncSession, company: UUID, user: User, document_id: str, doc_type: str, admission: str = "admitted", decided_by: str | None = None
) -> str:
  return await route_classified_document(
    session, document_id=document_id, company_id=str(company), user_id=str(user.id), doc_type=doc_type, admission=admission, decided_by=decided_by
  )  # type: ignore[arg-type]


def reading_lands_at_the_insert(monkeypatch: pytest.MonkeyPatch, document_id: str, reading: dict[str, Any]) -> None:
  """The document-extraction reader finishes between the routing's read of the document and its insert of the item."""
  insert = route_from_arkiv.insert_rows

  async def landed(session: AsyncSession, table: str, values: Any, *, returning: str = "*") -> Any:
    await session.execute(
      text("UPDATE document_attachments SET extracted_data = CAST(:x AS jsonb) WHERE id = CAST(:id AS uuid)"), {"x": json.dumps(reading), "id": document_id}
    )
    return await insert(session, table, values, returning=returning)

  monkeypatch.setattr(route_from_arkiv, "insert_rows", landed)


@pytest.fixture
def bank_checks(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
  """The (company, item) pairs the bank was asked about, in place of the look itself."""
  asked: list[tuple[str, str]] = []

  async def look(_session: AsyncSession, company_id: Any, inbox_item_id: Any, _log: Any = None) -> None:
    asked.append((str(company_id), str(inbox_item_id)))

  monkeypatch.setattr(agent_service, "propose_bank_match_for_inbox_item", look)
  return asked


def in_underlag(row: dict[str, Any]) -> bool:
  return row["routed_to_arkiv_at"] is None and row["routed_doc_type"] is None


@pytest.mark.asyncio
class TestRouteClassifiedDocument:
  async def test_never_queues_a_document_that_arrived_more_than_a_day_before_it_was_classified(self, session: AsyncSession, company: UUID, user: User) -> None:
    d = await doc(session, company, user, extracted={"lineItems": []}, created_at=datetime.now(UTC) - timedelta(days=8))
    assert await classified(session, company, user, d, "supplier_invoice") == "left"
    assert await items_of(session, d) == []

  async def test_queues_one_classified_within_the_day_it_arrived(self, session: AsyncSession, company: UUID, user: User) -> None:
    d = await doc(session, company, user, extracted={"lineItems": []}, created_at=datetime.now(UTC) - timedelta(hours=1))
    assert await classified(session, company, user, d, "supplier_invoice") == "queued"

  async def test_files_nothing_for_an_archive_only_upload_the_model_typed_as_a_receipt(self, session: AsyncSession, company: UUID, user: User) -> None:
    d = await doc(session, company, user, extraction_model="skipped:archive_only")
    assert await classified(session, company, user, d, "receipt", decided_by="model") == "left"
    assert await items_of(session, d) == []

  async def test_queues_an_archive_only_upload_when_a_person_types_it_in_dokument(self, session: AsyncSession, company: UUID, user: User) -> None:
    d = await doc(session, company, user, extraction_model="skipped:archive_only")
    assert await classified(session, company, user, d, "receipt", decided_by="human") == "queued"
    assert len(await items_of(session, d)) == 1

  async def test_queues_a_loose_upload_whose_reading_was_skipped_for_any_other_reason(self, session: AsyncSession, company: UUID, user: User) -> None:
    d = await doc(session, company, user, extraction_model="skipped:opted_out")
    assert await classified(session, company, user, d, "receipt", decided_by="model") == "queued"

  async def test_queues_a_receipt_that_arrived_any_other_way_with_the_underlag_readers_read(self, session: AsyncSession, company: UUID, user: User) -> None:
    d = await doc(session, company, user, extracted={"lineItems": []})
    assert await classified(session, company, user, d, "receipt") == "queued"
    [row] = await items_of(session, d)
    assert {k: row[k] for k in ("company_id", "user_id", "status", "source", "channel_context", "kind_hint", "extracted_data", "extraction_skipped")} == {
      "company_id": company,
      "user_id": user.id,
      "status": "received",
      "source": "upload",
      "channel_context": {"intake_source": "upload"},
      "kind_hint": "receipt",
      "extracted_data": {"lineItems": []},
      "extraction_skipped": False,
    }

  @pytest.mark.parametrize(
    ("upload_source", "source", "intake_source"),
    [
      ("file_upload", "upload", "upload"),
      ("camera", "upload", "upload"),
      ("scan", "upload", "upload"),
      ("api", "upload", "partner_api"),
      ("email", "email", "intake_email"),
      ("mail_hunt", "mail_hunt", "mailbox"),
      ("whatsapp", "whatsapp", "whatsapp"),
      ("e_invoice", "peppol", "peppol"),
      ("system", "upload", "system"),
      (None, "upload", "upload"),
    ],
  )
  async def test_keeps_the_door_a_document_came_through(
    self, session: AsyncSession, company: UUID, user: User, upload_source: str | None, source: str, intake_source: str
  ) -> None:
    # The upload door is read from the document row (the TS's "reads the upload door from the document row it fetched").
    d = await doc(session, company, user, extracted={"lineItems": []}, upload_source=upload_source)
    assert await classified(session, company, user, d, "receipt") == "queued"
    [row] = await items_of(session, d)
    assert (row["source"], row["channel_context"]) == (source, {"intake_source": intake_source})

  async def test_queues_a_credit_note_as_a_supplier_document_whose_reading_says_credit_note(self, session: AsyncSession, company: UUID, user: User) -> None:
    d = await doc(session, company, user, extracted={"documentKind": "supplier_invoice", "lineItems": []})
    assert await classified(session, company, user, d, "credit_note") == "queued"
    [row] = await items_of(session, d)
    assert (row["kind_hint"], row["extracted_data"]) == ("supplier_invoice", {"documentKind": "credit_note", "lineItems": []})

  async def test_queues_a_credit_note_the_inbox_never_read_without_inventing_a_reading(self, session: AsyncSession, company: UUID, user: User) -> None:
    d = await doc(session, company, user, extracted=None)
    assert await classified(session, company, user, d, "credit_note") == "queued"
    [row] = await items_of(session, d)
    assert (row["extracted_data"], row["extraction_skipped"]) == (None, True)

  async def test_fills_an_item_it_queued_unread_when_the_reading_landed_meanwhile_with_the_supplier_match_and_a_bank_check(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch, bank_checks: list[tuple[str, str]]
  ) -> None:
    supplier = uuid4()
    await session.execute(
      text("INSERT INTO suppliers (id, user_id, company_id, name) VALUES (:id, :u, :c, 'Elgiganten')"), {"id": supplier, "u": user.id, "c": company}
    )
    d = await doc(session, company, user)
    reading_lands_at_the_insert(monkeypatch, d, {"supplier": {"name": "Elgiganten"}})
    assert await classified(session, company, user, d, "receipt") == "queued"
    [row] = await items_of(session, d)
    assert (row["extracted_data"], row["extraction_skipped"]) == ({"supplier": {"name": "Elgiganten"}}, False)
    assert row["matched_supplier_id"] == supplier
    assert bank_checks == [(str(company), str(row["id"]))]

  async def test_leaves_an_item_it_queued_unread_for_the_reader_when_the_document_is_still_being_read(
    self, session: AsyncSession, company: UUID, user: User, bank_checks: list[tuple[str, str]]
  ) -> None:
    d = await doc(session, company, user)
    assert await classified(session, company, user, d, "receipt") == "queued"
    [row] = await items_of(session, d)
    assert (row["extracted_data"], row["extraction_skipped"]) == (None, True)
    assert bank_checks == []

  async def test_queues_even_when_the_look_after_filing_fails(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch, bank_checks: list[tuple[str, str]]
  ) -> None:
    d = await doc(session, company, user)
    reading_lands_at_the_insert(monkeypatch, d, {"supplier": {"name": "Elgiganten"}})
    async with refuse(session, "invoice_inbox_items", "UPDATE"):
      assert await classified(session, company, user, d, "receipt") == "queued"
    [row] = await items_of(session, d)
    assert (row["extracted_data"], row["extraction_skipped"]) == (None, True)
    assert bank_checks == []

  async def test_does_not_look_again_for_an_item_queued_with_its_reading(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch, bank_checks: list[tuple[str, str]]
  ) -> None:
    d = await doc(session, company, user, extracted={"lineItems": []})
    reading_lands_at_the_insert(monkeypatch, d, {"supplier": {"name": "Elgiganten"}})
    assert await classified(session, company, user, d, "receipt") == "queued"
    [row] = await items_of(session, d)
    assert row["extracted_data"] == {"lineItems": []}
    assert bank_checks == []

  async def test_leaves_a_receipt_alone_when_it_is_already_queued_booked_or_attached_to_a_voucher(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    queued = await doc(session, company, user, extracted={"lineItems": []})
    await item(session, company, user, queued)
    assert await classified(session, company, user, queued, "supplier_invoice") == "already_queued"
    matched = await doc(session, company, user, extracted={"lineItems": []})
    await item(session, company, user, matched, matched_transaction_id=await insert_transaction(session, company, user.id))
    assert await classified(session, company, user, matched, "supplier_invoice") == "booked"
    attached = await doc(session, company, user, extracted={"lineItems": []}, journal_entry_id=uuid4())
    assert await classified(session, company, user, attached, "receipt") == "booked"
    assert [len(await items_of(session, d)) for d in (queued, matched, attached)] == [1, 1, 0]

  async def test_takes_an_inbox_agreement_out_of_the_queue_and_puts_it_back_when_a_person_retypes_it(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    d = await doc(session, company, user, extracted={"lineItems": []})
    open_item = await item(session, company, user, d)
    booked = await item(session, company, user, d, matched_transaction_id=await insert_transaction(session, company, user.id))
    assert await classified(session, company, user, d, "agreement.loan") == "routed_to_arkiv"
    routed = await item_row(session, open_item)
    assert routed["routed_to_arkiv_at"] is not None
    assert routed["routed_doc_type"] == "agreement.loan"
    assert in_underlag(await item_row(session, booked))

    back = await doc(session, company, user, extracted={"lineItems": []})
    routed_item = await item(session, company, user, back, routed_to_arkiv_at=ROUTED_AT, routed_doc_type="agreement.loan")
    assert await classified(session, company, user, back, "receipt") == "requeued"
    assert in_underlag(await item_row(session, routed_item))

  async def test_does_nothing_for_a_held_document_an_unknown_one_or_a_document_that_is_not_the_companys(
    self, session: AsyncSession, company: UUID, user: User, other: UUID
  ) -> None:
    held = await doc(session, company, user, extracted={"lineItems": []})
    assert await classified(session, company, user, held, "receipt", "held") == "left"
    assert await items_of(session, held) == []
    unknown = await doc(session, company, user, extracted={"lineItems": []})
    routed = await item(session, company, user, unknown, routed_to_arkiv_at=ROUTED_AT, routed_doc_type="agreement.loan")
    assert await classified(session, company, user, unknown, "other") == "left"
    assert (await item_row(session, routed))["routed_doc_type"] == "agreement.loan"
    foreign = await doc(session, other, user, extracted={"lineItems": []})
    assert await classified(session, company, user, foreign, "receipt") == "not_found"
    assert await classified(session, company, user, str(uuid4()), "receipt") == "not_found"


@pytest.mark.asyncio
class TestAByteIdenticalCopy:
  """A copy of a document already booked or queued gets no second item: queueing it is a double-booking risk."""

  async def test_does_not_queue_a_copy_of_a_document_booked_on_a_verifikat(self, session: AsyncSession, company: UUID, user: User) -> None:
    await doc(session, company, user, sha256_hash=HASH, journal_entry_id=uuid4())
    copy = await doc(session, company, user, extracted={"lineItems": []}, sha256_hash=HASH)
    assert await classified(session, company, user, copy, "receipt") == "duplicate_of_queued_or_booked"
    assert await items_of(session, copy) == []

  async def test_does_not_queue_a_copy_of_a_document_that_already_has_an_inbox_item(self, session: AsyncSession, company: UUID, user: User) -> None:
    await item(session, company, user, await doc(session, company, user, sha256_hash=HASH))
    copy = await doc(session, company, user, extracted={"lineItems": []}, sha256_hash=HASH)
    assert await classified(session, company, user, copy, "receipt") == "duplicate_of_queued_or_booked"
    assert await items_of(session, copy) == []

  async def test_queues_it_when_the_copy_is_neither_booked_nor_queued(self, session: AsyncSession, company: UUID, user: User) -> None:
    await doc(session, company, user, sha256_hash=HASH)
    copy = await doc(session, company, user, extracted={"lineItems": []}, sha256_hash=HASH)
    assert await classified(session, company, user, copy, "receipt") == "queued"
    assert len(await items_of(session, copy)) == 1

  async def test_queues_it_when_no_other_document_of_the_company_has_the_same_content(
    self, session: AsyncSession, company: UUID, user: User, other: UUID
  ) -> None:
    await doc(session, other, user, sha256_hash=HASH, journal_entry_id=uuid4())
    only = await doc(session, company, user, extracted={"lineItems": []}, sha256_hash=HASH)
    assert await classified(session, company, user, only, "receipt") == "queued"

  async def test_throws_when_the_lookup_fails_so_the_handler_logs_it_instead_of_queueing_blind(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    d = await doc(session, company, user, extracted={"lineItems": []})

    async def boom(*_: Any) -> document_repository.Fetched:
      return document_repository.Fetched(rows=[], error={"message": "boom"})

    with monkeypatch.context() as patched:
      patched.setattr(document_repository, "fetch", boom)
      with pytest.raises(RuntimeError, match="duplicate lookup failed: boom"):
        await classified(session, company, user, d, "receipt")
    assert await items_of(session, d) == []


@pytest.mark.asyncio
class TestAPersonsTypeReachesTheItemInUnderlag:
  async def test_shows_a_receipt_the_inbox_read_as_a_supplier_invoice_as_a_receipt_once_a_person_says_so(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    d = await doc(session, company, user, extracted={"lineItems": []})
    queued = await item(session, company, user, d, kind_hint=None, extracted_data=READ_AS_INVOICE)
    assert shown(await item_row(session, queued)) == "supplier_invoice"
    assert await classified(session, company, user, d, "receipt", decided_by="human") == "retyped"
    row = await item_row(session, queued)
    assert in_underlag(row)
    assert (row["kind_hint"], row["extracted_data"]) == ("receipt", READ_AS_INVOICE)
    assert shown(row) == "receipt"

  async def test_leaves_the_inbox_readers_kind_alone_when_the_type_came_from_the_model(self, session: AsyncSession, company: UUID, user: User) -> None:
    d = await doc(session, company, user, extracted={"lineItems": []})
    queued = await item(session, company, user, d, kind_hint=None, extracted_data=READ_AS_INVOICE)
    assert await classified(session, company, user, d, "receipt", decided_by="model") == "already_queued"
    assert await classified(session, company, user, d, "receipt") == "already_queued"
    row = await item_row(session, queued)
    assert (row["kind_hint"], row["extracted_data"]) == (None, READ_AS_INVOICE)

  async def test_writes_nothing_when_the_item_already_shows_what_the_person_said(self, session: AsyncSession, company: UUID, user: User) -> None:
    as_invoice = await doc(session, company, user, extracted={"lineItems": []})
    await item(session, company, user, as_invoice, kind_hint="supplier_invoice", extracted_data=READ_AS_INVOICE)
    assert await classified(session, company, user, as_invoice, "supplier_invoice", decided_by="human") == "already_queued"
    as_receipt = await doc(session, company, user, extracted={"lineItems": []})
    receipt = await item(session, company, user, as_receipt, kind_hint="receipt", extracted_data=READ_AS_INVOICE)
    assert await classified(session, company, user, as_receipt, "receipt", decided_by="human") == "already_queued"
    row = await item_row(session, receipt)
    assert (row["kind_hint"], row["extracted_data"]) == ("receipt", READ_AS_INVOICE)

  async def test_shows_a_supplier_invoice_the_inbox_read_as_a_receipt_as_a_supplier_invoice_through_the_hint_alone(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    reading = {"documentKind": "receipt", "totals": {"total": 100}}
    d = await doc(session, company, user, extracted={"lineItems": []})
    queued = await item(session, company, user, d, kind_hint=None, extracted_data=reading)
    assert await classified(session, company, user, d, "supplier_invoice", decided_by="human") == "retyped"
    row = await item_row(session, queued)
    assert (row["kind_hint"], row["extracted_data"]) == ("supplier_invoice", reading)
    assert shown(row) == "supplier_invoice"

  async def test_makes_a_credit_note_of_a_supplier_invoice_the_inbox_read(self, session: AsyncSession, company: UUID, user: User) -> None:
    d = await doc(session, company, user, extracted={"lineItems": []})
    queued = await item(session, company, user, d, kind_hint=None, extracted_data=READ_AS_INVOICE)
    assert await classified(session, company, user, d, "credit_note", decided_by="human") == "retyped"
    row = await item_row(session, queued)
    assert (row["kind_hint"], row["extracted_data"]) == ("supplier_invoice", {**READ_AS_INVOICE, "documentKind": "credit_note"})
    assert shown(row) == "credit_note"

  async def test_makes_a_supplier_invoice_of_one_the_inbox_read_as_a_credit_note(self, session: AsyncSession, company: UUID, user: User) -> None:
    d = await doc(session, company, user, extracted={"lineItems": []})
    queued = await item(session, company, user, d, kind_hint="supplier_invoice", extracted_data={**READ_AS_INVOICE, "documentKind": "credit_note"})
    assert await classified(session, company, user, d, "supplier_invoice", decided_by="human") == "retyped"
    row = await item_row(session, queued)
    assert (row["kind_hint"], row["extracted_data"]) == ("supplier_invoice", READ_AS_INVOICE)
    assert shown(row) == "supplier_invoice"

  async def test_never_relabels_negative_amounts_as_a_payable(self, session: AsyncSession, company: UUID, user: User) -> None:
    credit = {"documentKind": "supplier_invoice", "totals": {"subtotal": -80, "vatAmount": -20, "total": -100}}
    d = await doc(session, company, user, extracted={"lineItems": []})
    queued = await item(session, company, user, d, kind_hint=None, extracted_data=credit)
    assert await classified(session, company, user, d, "supplier_invoice", decided_by="human") == "retyped"
    row = await item_row(session, queued)
    assert (row["kind_hint"], row["extracted_data"]) == ("supplier_invoice", credit)
    assert shown(row) == "credit_note"

  async def test_uses_the_documents_reading_when_the_item_has_none_and_invents_none_when_neither_was_read(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    document_reading = {"documentKind": "supplier_invoice", "lineItems": []}
    read = await doc(session, company, user, extracted=document_reading)
    queued = await item(session, company, user, read, kind_hint=None, extracted_data=None)
    assert await classified(session, company, user, read, "credit_note", decided_by="human") == "retyped"
    row = await item_row(session, queued)
    assert (row["kind_hint"], row["extracted_data"]) == ("supplier_invoice", {**document_reading, "documentKind": "credit_note"})

    unread = await doc(session, company, user, extracted=None)
    bare = await item(session, company, user, unread, kind_hint=None, extracted_data=None)
    assert await classified(session, company, user, unread, "credit_note", decided_by="human") == "retyped"
    row = await item_row(session, bare)
    assert (row["kind_hint"], row["extracted_data"]) == ("supplier_invoice", None)

  async def test_puts_a_routed_item_back_with_what_the_person_said_in_one_write(self, session: AsyncSession, company: UUID, user: User) -> None:
    d = await doc(session, company, user, extracted={"lineItems": []})
    routed = await item(session, company, user, d, kind_hint=None, extracted_data=READ_AS_INVOICE, routed_to_arkiv_at=ROUTED_AT, routed_doc_type="agreement")
    assert await classified(session, company, user, d, "receipt", decided_by="human") == "requeued"
    row = await item_row(session, routed)
    assert in_underlag(row)
    assert row["kind_hint"] == "receipt"

  async def test_keeps_what_an_item_was_booked_as_when_it_was_booked_between_the_read_and_the_write(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    d = await doc(session, company, user, extracted={"lineItems": []})
    queued = await item(session, company, user, d, kind_hint=None, extracted_data=READ_AS_INVOICE)
    write = route_from_arkiv._write

    async def booked_meanwhile(s: AsyncSession, sql: str, params: dict[str, Any], step: str) -> list[dict[str, Any]]:
      async with replica(s):
        await s.execute(text("UPDATE invoice_inbox_items SET created_journal_entry_id = :je WHERE id = CAST(:id AS uuid)"), {"je": uuid4(), "id": queued})
      return await write(s, sql, params, step)

    monkeypatch.setattr(route_from_arkiv, "_write", booked_meanwhile)
    assert await classified(session, company, user, d, "receipt", decided_by="human") == "booked"
    assert (await item_row(session, queued))["kind_hint"] is None

  async def test_throws_when_the_write_fails_so_the_handler_logs_it(self, session: AsyncSession, company: UUID, user: User) -> None:
    d = await doc(session, company, user, extracted={"lineItems": []})
    queued = await item(session, company, user, d, kind_hint=None, extracted_data=READ_AS_INVOICE)
    async with refuse(session, "invoice_inbox_items", "UPDATE"):
      with pytest.raises(route_from_arkiv.RouteFromArkivError, match="inbox item update failed: .*boom"):
        await classified(session, company, user, d, "receipt", decided_by="human")
    # The refusal is contained: the caller's transaction (the handler's request session) carries on.
    assert (await item_row(session, queued))["kind_hint"] is None


@pytest.mark.asyncio
class TestSectionVisibility:
  async def test_keeps_a_document_in_underlag_when_the_company_cannot_see_the_dokument_section_and_still_queues_a_receipt(
    self, session: AsyncSession, company: UUID, user: User, other: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "ARKIV_COMPANY_IDS", "")
    d = await doc(session, company, user, extracted={"lineItems": []})
    waiting = await item(session, company, user, d)
    assert await classified(session, company, user, d, "other") == "left"
    assert await classified(session, company, user, d, "agreement.loan") == "left"
    assert in_underlag(await item_row(session, waiting))

    monkeypatch.setattr(settings, "ARKIV_COMPANY_IDS", str(other))
    receipt = await doc(session, company, user, extracted={"lineItems": []})
    assert await classified(session, company, user, receipt, "receipt") == "queued"
    assert len(await items_of(session, receipt)) == 1


@pytest.mark.asyncio
class TestRouteStaleQueueItems:
  async def test_asks_nothing_when_no_company_sees_the_dokument_section(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "ARKIV_COMPANY_IDS", "")
    d = await doc(session, company, user, doc_type="agreement.loan", admission="admitted")
    waiting = await item(session, company, user, d)
    assert await route_stale_queue_items(session) == 0
    assert in_underlag(await item_row(session, waiting))

  async def test_routes_only_the_rows_of_the_companies_that_see_the_section(
    self, session: AsyncSession, company: UUID, user: User, other: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    outside = await make_company(session, user, name="Tredje AB", active=False)
    monkeypatch.setattr(settings, "ARKIV_COMPANY_IDS", f"{company},{other}")
    loan = await item(session, company, user, await doc(session, company, user, doc_type="agreement.loan", admission="admitted"))
    receipt = await item(session, other, user, await doc(session, other, user, doc_type="receipt", admission="admitted"))
    held = await item(session, other, user, await doc(session, other, user, doc_type="other", admission="held"))
    hidden = await item(session, outside, user, await doc(session, outside, user, doc_type="agreement.loan", admission="admitted"))
    assert await route_stale_queue_items(session) == 1
    row = await item_row(session, loan)
    assert row["routed_to_arkiv_at"] is not None
    assert row["routed_doc_type"] == "agreement.loan"
    for untouched in (receipt, held, hidden):
      assert in_underlag(await item_row(session, untouched))

  async def test_scans_every_company_when_the_section_is_open_for_everyone(
    self, session: AsyncSession, company: UUID, user: User, other: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "ARKIV_COMPANY_IDS", "*")
    assert await route_stale_queue_items(session) == 0
    loan = await item(session, other, user, await doc(session, other, user, doc_type="agreement.loan", admission="admitted"))
    assert await route_stale_queue_items(session) == 1
    assert (await item_row(session, loan))["routed_doc_type"] == "agreement.loan"


@pytest.mark.asyncio
class TestRequeueHiddenRoutedItems:
  async def test_brings_back_every_routed_row_when_no_company_sees_the_section(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "ARKIV_COMPANY_IDS", "")
    d = await doc(session, company, user)
    first = await item(session, company, user, d, routed_to_arkiv_at=ROUTED_AT, routed_doc_type="agreement.loan")
    second = await item(session, company, user, d, routed_to_arkiv_at=ROUTED_AT, routed_doc_type="minutes.board")
    assert await requeue_hidden_routed_items(session) == 2
    for routed in (first, second):
      assert in_underlag(await item_row(session, routed))

  async def test_brings_back_the_routed_rows_of_the_companies_outside_the_section_only(
    self, session: AsyncSession, company: UUID, user: User, other: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    outside = await make_company(session, user, name="Tredje AB", active=False)
    monkeypatch.setattr(settings, "ARKIV_COMPANY_IDS", f"{company},{other}")
    shown_routed = await item(session, company, user, await doc(session, company, user), routed_to_arkiv_at=ROUTED_AT, routed_doc_type="agreement.loan")
    hidden = await item(session, outside, user, await doc(session, outside, user), routed_to_arkiv_at=ROUTED_AT, routed_doc_type="agreement.loan")
    assert await requeue_hidden_routed_items(session) == 1
    assert in_underlag(await item_row(session, hidden))
    assert (await item_row(session, shown_routed))["routed_doc_type"] == "agreement.loan"

  async def test_writes_nothing_when_no_routed_row_is_hidden(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ARKIV_COMPANY_IDS", "")
    waiting = await item(session, company, user, await doc(session, company, user))
    assert await requeue_hidden_routed_items(session) == 0
    assert in_underlag(await item_row(session, waiting))

  async def test_touches_nothing_when_the_section_is_open_for_everyone(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "ARKIV_COMPANY_IDS", "*")
    routed = await item(session, company, user, await doc(session, company, user), routed_to_arkiv_at=ROUTED_AT, routed_doc_type="agreement.loan")
    assert await requeue_hidden_routed_items(session) == 0
    assert (await item_row(session, routed))["routed_doc_type"] == "agreement.loan"

  async def test_throws_on_a_failed_update_so_the_sweep_logs_it(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "ARKIV_COMPANY_IDS", "")
    routed = await item(session, company, user, await doc(session, company, user), routed_to_arkiv_at=ROUTED_AT, routed_doc_type="agreement.loan")
    async with refuse(session, "invoice_inbox_items", "UPDATE"):
      with pytest.raises(route_from_arkiv.RouteFromArkivError, match="routed item requeue failed: .*boom"):
        await requeue_hidden_routed_items(session)
    assert (await item_row(session, routed))["routed_doc_type"] == "agreement.loan"


class TestInboxSawABill:
  def test_keeps_the_companys_own_invoice_in_underlag_whatever_arkiv_typed_it(self) -> None:
    own = {"documentKind": "other", "sellerIsOwnCompany": True, "supplier": {"name": None}, "totals": {"total": None}}
    assert inbox_saw_a_bill(own, "customer_invoice") is True
    assert inbox_saw_a_bill({k: v for k, v in own.items() if k != "sellerIsOwnCompany"}, "customer_invoice") is False

  def test_keeps_what_the_inbox_read_as_a_receipt_or_supplier_invoice_whatever_arkiv_typed_it(self) -> None:
    assert inbox_saw_a_bill({"documentKind": "supplier_invoice"}, "customer_invoice") is True
    assert inbox_saw_a_bill({"documentKind": "receipt"}, "other") is True
    assert inbox_saw_a_bill({"documentKind": "credit_note"}, "other") is True

  def test_keeps_an_amount_on_a_government_letter_or_on_a_document_arkiv_could_only_call_other(self) -> None:
    assert inbox_saw_a_bill({"documentKind": "government_letter", "totals": {"total": 86}}, "decision.skatteverket") is True
    assert inbox_saw_a_bill({"documentKind": "other", "totals": {"total": 16.4}}, "other") is True

  def test_keeps_an_amount_paid_out_a_negative_total_is_an_amount_too(self) -> None:
    assert inbox_saw_a_bill({"documentKind": "other", "totals": {"total": -1500}}, "other") is True
    assert inbox_saw_a_bill({"documentKind": "other", "totals": {"total": "-1500"}}, "other") is True
    assert inbox_saw_a_bill({"documentKind": "government_letter", "totals": {"total": -86}}, "decision.skatteverket") is True
    # Still only where the readers leave it open: a typed document goes to its page.
    assert inbox_saw_a_bill({"documentKind": "other", "totals": {"total": -1500}}, "minutes.board") is False
    assert inbox_saw_a_bill({"documentKind": "other", "totals": {"total": 0}}, "other") is False

  def test_lets_go_of_a_letter_with_nothing_to_pay_an_agreement_with_an_amount_and_anything_never_read(self) -> None:
    assert inbox_saw_a_bill({"documentKind": "government_letter", "totals": {"total": None}}, "registration.bolagsverket") is False
    assert inbox_saw_a_bill({"documentKind": "other", "totals": {"total": 5000}}, "minutes.board") is False
    assert inbox_saw_a_bill(None, "other") is False


@pytest.mark.asyncio
class TestRoutingABillTheInboxSaw:
  async def test_leaves_it_in_the_queue_when_arkiv_types_it_as_something_else(self, session: AsyncSession, company: UUID, user: User) -> None:
    d = await doc(session, company, user, extracted={"lineItems": []})
    bill = await item(session, company, user, d, extracted_data={"documentKind": "government_letter", "totals": {"total": 86}})
    assert await classified(session, company, user, d, "decision.skatteverket") == "left"
    assert in_underlag(await item_row(session, bill))

  async def test_leaves_a_payout_advice_arkiv_could_only_call_other_in_the_queue(self, session: AsyncSession, company: UUID, user: User) -> None:
    d = await doc(session, company, user, extracted={"lineItems": []})
    advice = await item(session, company, user, d, extracted_data={"documentKind": "other", "totals": {"total": -1500}})
    assert await classified(session, company, user, d, "other") == "left"
    assert in_underlag(await item_row(session, advice))

  async def test_still_routes_an_other_document_with_no_amount_on_it(self, session: AsyncSession, company: UUID, user: User) -> None:
    d = await doc(session, company, user, extracted={"lineItems": []})
    letter = await item(session, company, user, d, extracted_data={"documentKind": "other", "totals": {"total": None}})
    assert await classified(session, company, user, d, "other") == "routed_to_arkiv"
    row = await item_row(session, letter)
    assert row["routed_to_arkiv_at"] is not None
    assert row["routed_doc_type"] == "other"

  async def test_is_left_in_the_queue_by_the_nightly_catch_up_too(self, session: AsyncSession, company: UUID, user: User) -> None:
    bill = await item(
      session, company, user, await doc(session, company, user, doc_type="other", admission="admitted"), extracted_data={"documentKind": "receipt"}
    )
    deal = await item(
      session, company, user, await doc(session, company, user, doc_type="agreement.loan", admission="admitted"), extracted_data={"documentKind": "other"}
    )
    payout = await item(
      session,
      company,
      user,
      await doc(session, company, user, doc_type="other", admission="admitted"),
      extracted_data={"documentKind": "other", "totals": {"total": -1500}},
    )
    assert await route_stale_queue_items(session) == 1
    assert in_underlag(await item_row(session, bill))
    assert in_underlag(await item_row(session, payout))
    assert (await item_row(session, deal))["routed_doc_type"] == "agreement.loan"


PAYROLL_LIST = {"documentKind": "other", "totals": {"total": None}, "prominentAmounts": [38300, 26885, 11415]}


class TestPutInUnderlagByAPerson:
  @pytest.mark.parametrize(
    ("columns", "upload_source", "expected"),
    [
      ({"source": "upload", "channel_context": None}, "file_upload", True),
      ({"source": "upload"}, "camera", True),
      ({"source": "upload", "channel_context": {}}, "scan", True),
      # The person's door filing an item for bytes the company already had from another door is still their upload.
      ({"source": "upload", "channel_context": None}, "email", True),
      # Arkiv's queueing, MCP (stamped, and from before the stamp), a partner delivery, a digital mailbox.
      ({"source": "upload", "channel_context": {"intake_source": "upload"}}, "file_upload", False),
      ({"source": "upload", "channel_context": {"intake_source": "mcp"}}, "api", False),
      ({"source": "upload", "channel_context": None}, "api", False),
      ({"source": "upload", "channel_context": {"channel": "partner_api", "intake_source": "partner_api"}}, "file_upload", False),
      ({"source": "upload", "channel_context": {"intake_source": "kivra"}}, "file_upload", False),
      ({"source": "email", "channel_context": None}, "file_upload", False),
      ({"source": "whatsapp", "channel_context": None}, "file_upload", False),
      ({"source": "mail_hunt", "channel_context": None}, "file_upload", False),
      ({"source": "peppol", "channel_context": None}, "file_upload", False),
    ],
  )
  def test_is_told_apart_from_every_other_door_that_files_source_upload_by_the_missing_door_stamp(
    self, columns: dict[str, Any], upload_source: str, expected: bool
  ) -> None:
    assert put_in_underlag_by_a_person(columns, upload_source) is expected


@pytest.mark.asyncio
class TestADocumentAPersonUploadedIntoUnderlag:
  """crm#1954: a payroll list a person uploaded in Underlag to match against the salary payout."""

  async def uploaded(self, session: AsyncSession, company: UUID, user: User) -> tuple[str, str]:
    d = await doc(session, company, user, extracted={"lineItems": []}, upload_source="file_upload")
    return d, await item(session, company, user, d, source="upload", channel_context=None, extracted_data=PAYROLL_LIST)

  @pytest.mark.parametrize("doc_type", ["other", "agreement.loan", "minutes.board"])
  async def test_stays_in_underlag_when_the_model_types_it(self, session: AsyncSession, company: UUID, user: User, doc_type: str) -> None:
    d, mine = await self.uploaded(session, company, user)
    assert await classified(session, company, user, d, doc_type, decided_by="model") == "left"
    assert in_underlag(await item_row(session, mine))

  async def test_stays_when_the_type_is_replayed_without_saying_who_decided_it(self, session: AsyncSession, company: UUID, user: User) -> None:
    d, mine = await self.uploaded(session, company, user)
    assert await classified(session, company, user, d, "other") == "left"
    assert in_underlag(await item_row(session, mine))

  async def test_still_leaves_underlag_when_a_person_retypes_it_in_dokument(self, session: AsyncSession, company: UUID, user: User) -> None:
    d, mine = await self.uploaded(session, company, user)
    assert await classified(session, company, user, d, "agreement.loan", decided_by="human") == "routed_to_arkiv"
    row = await item_row(session, mine)
    assert row["routed_to_arkiv_at"] is not None
    assert row["routed_doc_type"] == "agreement.loan"

  @pytest.mark.parametrize(
    ("doc_type", "upload_source", "columns"),
    [
      pytest.param("agreement.loan", "email", {"source": "email", "channel_context": None}, id="an e-mailed agreement"),
      pytest.param("other", "email", {"source": "email", "channel_context": None}, id="an e-mailed document Arkiv could only call other"),
      pytest.param("minutes.board", "whatsapp", {"source": "whatsapp", "channel_context": {"channel": "whatsapp"}}, id="a WhatsApp photo of minutes"),
      pytest.param("other", "api", {"source": "upload", "channel_context": {"intake_source": "mcp"}}, id="an MCP upload"),
      pytest.param("other", "api", {"source": "upload", "channel_context": None}, id="an MCP upload from before the stamp"),
      pytest.param(
        "agreement.lease",
        "file_upload",
        {"source": "upload", "channel_context": {"channel": "partner_api", "intake_source": "partner_api"}},
        id="a partner delivery",
      ),
      pytest.param("other", "e_invoice", {"source": "peppol", "channel_context": {"channel": "peppol"}}, id="a Peppol delivery"),
    ],
  )
  async def test_still_routes_what_came_through_another_door_with_no_bill_in_it(
    self, session: AsyncSession, company: UUID, user: User, doc_type: str, upload_source: str, columns: dict[str, Any]
  ) -> None:
    d = await doc(session, company, user, extracted={"lineItems": []}, upload_source=upload_source)
    delivered = await item(session, company, user, d, extracted_data=PAYROLL_LIST, **columns)
    assert await classified(session, company, user, d, doc_type, decided_by="model") == "routed_to_arkiv"
    row = await item_row(session, delivered)
    assert row["routed_to_arkiv_at"] is not None
    assert row["routed_doc_type"] == doc_type

  async def test_is_skipped_by_the_catch_up_which_still_routes_what_came_through_another_door(self, session: AsyncSession, company: UUID, user: User) -> None:
    async def filed(doc_type: str, upload_source: str, **columns: Any) -> str:
      d = await doc(session, company, user, doc_type=doc_type, admission="admitted", upload_source=upload_source)
      return await item(session, company, user, d, extracted_data=PAYROLL_LIST, **columns)

    mine = await filed("other", "file_upload", source="upload", channel_context=None)
    mail = await filed("agreement.loan", "email", source="email", channel_context=None)
    mcp = await filed("other", "api", source="upload", channel_context={"intake_source": "mcp"})
    assert await route_stale_queue_items(session) == 2
    assert in_underlag(await item_row(session, mine))
    assert (await item_row(session, mail))["routed_doc_type"] == "agreement.loan"
    assert (await item_row(session, mcp))["routed_doc_type"] == "other"


class TestPersonsAnswerReadsAnEmptyReadingAsPresent:
  def test_relabels_an_empty_reading(self) -> None:
    # Python-only: TS's `!!reading` is true for {} (the finding's Node value), Python's bool({}) is not.
    answer = route_from_arkiv.persons_answer("credit_note", {"kind_hint": "supplier_invoice", "extracted_data": {}}, None)
    assert answer == {"extracted_data": {"documentKind": "credit_note"}}
