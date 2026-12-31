"""Port of duplicate-upload-state.test.ts (9 cases, src/extensions/general/invoice-inbox/__tests__). PH 225: a file the
company already had joins the item that came in first, and the upload answer says where that item stands. crm#1954: a
person's re-upload of their own upload that Arkiv took brings it back to Underlag.

The earlier item and its document are real rows; the processing-history append is recorded, as the TS mocked it.
"""

import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.audit.processing_history import AppendEventInput
from api.models.user import User
from api.settings import settings
from api.supplier_invoices import upload_and_extract
from api.supplier_invoices.upload_and_extract import duplicate_item_state
from api.tests.banking.conftest import insert_document, insert_inbox_item, insert_transaction, replica
from api.tests.fixtures.pg import Seeded, insert_fiscal_period, insert_posted_journal_entry
from api.tests.purchasing.conftest import fetch_row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FILE = {"name": "kvitto.pdf", "buffer": bytes(8), "type": "application/pdf"}
CREATED_AT = datetime(2026, 9, 30, 13, 43, 20, tzinfo=UTC)
ROUTED_AT = datetime(2026, 11, 20, 8, 7, tzinfo=UTC)


class Upload:
  """The earlier item of a document of the company, and the same bytes uploaded again."""

  def __init__(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.company, self.user = session, company, user
    self.history: list[dict[str, Any]] = []
    self.document: UUID | None = None

    async def append(_session: AsyncSession, event: AppendEventInput) -> None:
      self.history.append(dict(event.payload))

    monkeypatch.setattr(upload_and_extract, "append_processing_history_with_session", append)

  async def earlier(self, *, doc_type: str = "receipt", kind: str = "receipt", upload_source: str = "file_upload", **columns: Any) -> UUID:
    self.document = await insert_document(self.session, self.company, self.user.id)
    values = {"source": "upload", "created_at": CREATED_AT, "extracted_data": json.dumps({"documentKind": kind}), **columns}
    # The pointers name rows the cases do not need.
    async with replica(self.session):
      await self.session.execute(
        text(
          "UPDATE document_attachments SET doc_type = :t, admission_state = 'admitted', upload_source = :s, extracted_data = CAST(:r AS jsonb) WHERE id = :d"
        ),
        {"t": doc_type, "s": upload_source, "r": json.dumps({"documentKind": kind}), "d": self.document},
      )
      return await insert_inbox_item(self.session, self.company, self.user.id, document_id=self.document, **values)

  async def again(self, *, upload_source: str = "file_upload", opts: dict[str, Any] | None = None) -> dict[str, Any]:
    doc = {"id": str(self.document), "mime_type": "application/pdf", "deduplicated": True, "upload_source": upload_source}
    return await upload_and_extract.process_archived_document(self.session, str(self.user.id), str(self.company), doc, FILE, "upload", None, None, opts)

  async def items(self) -> int:
    return (await self.session.execute(text("SELECT count(*) FROM invoice_inbox_items WHERE company_id = :c"), {"c": self.company})).scalar_one()


@pytest.fixture
def upload(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> Upload:
  return Upload(session, company, user, monkeypatch)


async def holder(session: AsyncSession, company: UUID, user: User, column: str) -> UUID:
  """A real row for the item's pointer: the guarded write re-checks its foreign key, so an invented id would fail there
  whether the guard holds or not."""
  if column == "matched_transaction_id":
    return await insert_transaction(session, company, user.id)
  if column == "created_journal_entry_id":
    period = await insert_fiscal_period(session, user.id, company)
    return await insert_posted_journal_entry(session, Seeded(user.id, company, period), voucher_number=1)
  statement = """
    WITH s AS (INSERT INTO suppliers (company_id, user_id, name, supplier_type) VALUES (:c, :u, 'Konsult AB', 'swedish_business') RETURNING id)
    INSERT INTO supplier_invoices (company_id, user_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, status)
    SELECT :c, :u, s.id, 1, 'F-1', DATE '2026-06-15', DATE '2026-07-15', 'approved' FROM s RETURNING id
  """
  return (await session.execute(text(statement), {"c": company, "u": user.id})).scalar_one()


class TestDuplicateItemState:
  async def test_booked_when_a_supplier_invoice_or_a_verifikat_holds_the_item(self) -> None:
    assert duplicate_item_state({"created_supplier_invoice_id": "si-1", "created_journal_entry_id": None}) == "booked"
    assert duplicate_item_state({"created_supplier_invoice_id": None, "created_journal_entry_id": "je-1"}) == "booked"

  async def test_arkiv_when_arkiv_took_it_out_of_the_inbox_inbox_otherwise(self) -> None:
    held_by_nothing = {"created_supplier_invoice_id": None, "created_journal_entry_id": None}
    assert duplicate_item_state({**held_by_nothing, "routed_to_arkiv_at": "2026-10-27T15:12:00Z"}) == "arkiv"
    assert duplicate_item_state({**held_by_nothing, "routed_to_arkiv_at": None}) == "inbox"


class TestContentTheCompanyAlreadyHad:
  async def test_names_the_booked_item_the_upload_joined_and_when_it_came_in(self, upload: Upload) -> None:
    item = await upload.earlier(created_journal_entry_id=uuid4(), matched_transaction_id=uuid4())
    result = await upload.again()
    assert (result["inbox_item_id"], result["duplicate"], result["skip_reason"]) == (str(item), True, "duplicate_content")
    assert result["duplicate_of"]["state"] == "booked"
    assert datetime.fromisoformat(result["duplicate_of"]["received_at"]) == CREATED_AT
    # Nothing new is filed for the second copy.
    assert await upload.items() == 1

  async def test_names_an_open_earlier_item_as_still_in_the_inbox(self, upload: Upload) -> None:
    await upload.earlier()
    assert (await upload.again())["duplicate_of"]["state"] == "inbox"


class TestAPersonsReuploadOfTheirOwnUploadThatArkivTook:
  @pytest.fixture(autouse=True)
  def _section(self, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    # The company sees the Dokument section, so the replayed routing could take the item out again.
    monkeypatch.setattr(settings, "ARKIV_COMPANY_IDS", str(company))

  ROUTED: dict[str, Any] = {"routed_to_arkiv_at": ROUTED_AT, "routed_doc_type": "other", "kind": "other"}

  async def test_brings_the_item_back_to_underlag_and_says_it_is_there_and_the_routing_leaves_it(self, session: AsyncSession, upload: Upload) -> None:
    item = await upload.earlier(doc_type="other", **self.ROUTED)
    result = await upload.again(opts={"deferExtraction": True})
    assert (result["inbox_item_id"], result["duplicate"], result["duplicate_of"]["state"]) == (str(item), True, "inbox")
    # The routing replayed for the deduplicated document does not take it out again, and nothing new is filed.
    row = await fetch_row(session, "invoice_inbox_items", item)
    assert (row["routed_to_arkiv_at"], row["routed_doc_type"]) == (None, None)
    assert await upload.items() == 1
    assert (upload.history[0]["reason"], upload.history[0]["requeued_from_arkiv"]) == ("duplicate_content", True)

  @pytest.mark.parametrize("column", ["created_supplier_invoice_id", "created_journal_entry_id", "matched_transaction_id"])
  async def test_keeps_answering_arkiv_when_the_item_was_booked_or_matched_between_the_read_and_the_write(
    self, session: AsyncSession, company: UUID, user: User, upload: Upload, monkeypatch: pytest.MonkeyPatch, column: str
  ) -> None:
    item = await upload.earlier(**self.ROUTED)
    taken_by = await holder(session, company, user, column)
    fetch = upload_and_extract.repository.fetch

    async def taken_meanwhile(s: AsyncSession, sql: str, params: dict[str, Any] | None = None) -> Any:
      if "SET routed_to_arkiv_at = NULL" in sql:
        await session.execute(text(f"UPDATE invoice_inbox_items SET {column} = :v WHERE id = :id"), {"v": taken_by, "id": item})
      return await fetch(s, sql, params)

    monkeypatch.setattr(upload_and_extract.repository, "fetch", taken_meanwhile)
    result = await upload.again()
    assert result["duplicate_of"]["state"] == "arkiv"
    assert upload.history[0]["requeued_from_arkiv"] is False
    assert (await fetch_row(session, "invoice_inbox_items", item))["routed_to_arkiv_at"] == ROUTED_AT

  @pytest.mark.parametrize(("column", "state"), [("created_journal_entry_id", "booked"), ("matched_transaction_id", "arkiv")])
  async def test_leaves_an_item_that_is_booked_or_matched_to_a_bank_row_as_it_stands(
    self, session: AsyncSession, upload: Upload, column: str, state: str
  ) -> None:
    item = await upload.earlier(**self.ROUTED, **{column: uuid4()})
    assert (await upload.again())["duplicate_of"]["state"] == state
    assert (await fetch_row(session, "invoice_inbox_items", item))["routed_to_arkiv_at"] == ROUTED_AT

  async def test_does_not_bring_back_an_item_that_came_through_another_door_nor_for_a_delivery_that_is_not_a_person(
    self, session: AsyncSession, upload: Upload
  ) -> None:
    # An agreement that arrived by e-mail stays in Arkiv: the routing would take it out again.
    mailed = await upload.earlier(upload_source="email", **{**self.ROUTED, "source": "email"})
    assert (await upload.again(upload_source="email"))["duplicate_of"]["state"] == "arkiv"
    assert (await fetch_row(session, "invoice_inbox_items", mailed))["routed_to_arkiv_at"] == ROUTED_AT

    # A partner delivery of the same bytes is not a person in Underlag.
    own = await upload.earlier(**self.ROUTED)
    partner = {"channelContext": {"channel": "partner_api", "intake_source": "partner_api"}}
    assert (await upload.again(opts=partner))["duplicate_of"]["state"] == "arkiv"
    assert (await fetch_row(session, "invoice_inbox_items", own))["routed_to_arkiv_at"] == ROUTED_AT
