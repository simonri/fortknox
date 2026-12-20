"""Port of tests/pg/credited-underlag-registers-again.pg.test.ts: an invoice registered on the wrong supplier, credited,
and its underlag registered again on the right one, through the doors an agent and a person use: the staged conversion
(gnubok_create_supplier_invoice_from_inbox, approved as a person approves it) and POST /supplier-invoices with the
document.

Before the credit the item and the document are refused, as they always were. After it, the registration goes through:
the credited verifikat keeps the original document row (the immutability trigger is never asked to move it), the new
registration verifikat gets a byte-identical copy of its own, the item names the new invoice, and "Ångra kreditering" on
the credited invoice is refused, since it would book the purchase twice.

The bytes are in the test's own storage folder, where the TS read them from a stand-in for the bucket.

The release itself is the pinned tree's and waits for its owners: purchasing's delta rows (create.ts, credit.ts and
manage.ts are at the old pin) and agent.api.20 (src/lib/operations/inbox-convert.ts; api.documents.inbox_convert is its
old-pin predecessor). Until then the two cases that run no stub are expected failures, and the staged one waits for
mcp's tool registry and agent's commitPendingOperation (FOLLOWUPS).
"""

import hashlib
import json
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.agent.service import commit_pending_operation
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.document_service import upload_documents_bucket_object
from api.bookkeeping.engine import reverse_entry
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.api_schemas.purchasing import CreateSupplierInvoiceSchema
from api.common.logger import create_logger
from api.documents import inbox_convert
from api.mcp.service import execute_gnubok_tool
from api.supplier_invoices.create import CreateSupplierInvoiceResult, create_supplier_invoice
from api.supplier_invoices.credit import credit_supplier_invoice
from api.supplier_invoices.manage import uncredit_supplier_invoice
from api.tests.fixtures.pg import scalar, seed_company
from api.tests.port_manifest import behind_pin
from api.tests.purchasing.purchasing_fakes import install as install_owner_fakes
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

AWAITS_THE_RELEASE = behind_pin("files", "src/lib/supplier-invoices/create.ts", "a credited invoice releases its underlag")

PDF = b"%PDF-1.4 the supplier invoice as it was received"
NUMBER = "F-2041"
A_PERSON = CommitActor(type="user")
log = create_logger("credited-underlag-registers-again")


@dataclass(frozen=True, slots=True)
class Seed:
  user_id: UUID
  company_id: UUID
  wrong: UUID
  right: UUID


@dataclass(frozen=True, slots=True)
class Credited:
  document_id: UUID
  item: UUID
  wrong_invoice: str
  wrong_entry: UUID


@pytest.fixture(autouse=True)
def _unported_owners(monkeypatch: pytest.MonkeyPatch) -> None:
  """Stands in for the owners' functions that are still PortStubs (vat's treatmentDeductsInputVat among them)."""
  install_owner_fakes(monkeypatch)


async def _emit_nothing(_event: Any) -> None:
  pass


async def seed(session: AsyncSession) -> Seed:
  s = await seed_company(session)
  ids = {"u": s.user_id, "c": s.company_id}
  await session.execute(
    text("""
      INSERT INTO company_settings (user_id, company_id, entity_type, accounting_method, vat_registered, company_name, org_number)
      VALUES (:u, :c, 'aktiebolag', 'accrual', true, 'Konsultbolaget AB', '556677-8899')
    """),
    ids,
  )
  for number, name, cls, kind, normal in (
    ("2440", "Leverantörsskulder", 2, "liability", "credit"),
    ("2641", "Ingående moms", 2, "asset", "debit"),
    ("6200", "Tele och post", 6, "expense", "debit"),
  ):
    await session.execute(
      text("""
        INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance)
        VALUES (:u, :c, :number, :name, :cls, :kind, :normal) ON CONFLICT DO NOTHING
      """),
      {**ids, "number": number, "name": name, "cls": cls, "kind": kind, "normal": normal},
    )

  async def supplier(name: str, org: str) -> UUID:
    return await scalar(  # type: ignore[no-any-return]
      session,
      """
      INSERT INTO suppliers (user_id, company_id, name, org_number, supplier_type, default_currency)
      VALUES (:u, :c, :name, :org, 'swedish_business', 'SEK') RETURNING id
      """,
      **ids,
      name=name,
      org=org,
    )

  return Seed(s.user_id, s.company_id, await supplier("Fel Leverantör AB", "559900-1234"), await supplier("Rätt Leverantör AB", "559900-5678"))


async def document(session: AsyncSession, s: Seed) -> UUID:
  """The supplier's PDF, as the inbox archived it."""
  document_id = uuid4()
  storage_path = f"documents/{s.company_id}/{document_id}.pdf"
  assert await upload_documents_bucket_object(storage_path, PDF, "application/pdf", upsert=False) is None
  await session.execute(
    text("""
      INSERT INTO document_attachments (id, company_id, user_id, storage_path, file_name, sha256_hash, mime_type)
      VALUES (:id, :c, :u, :path, 'faktura.pdf', :sha, 'application/pdf')
    """),
    {"id": document_id, "c": s.company_id, "u": s.user_id, "path": storage_path, "sha": hashlib.sha256(PDF).hexdigest()},
  )
  return document_id


async def inbox_item(session: AsyncSession, s: Seed, document_id: UUID) -> UUID:
  item_id = uuid4()
  reading = {
    "documentKind": "supplier_invoice",
    "supplier": {"name": "Rätt Leverantör AB", "orgNumber": "559900-5678"},
    "invoice": {"invoiceNumber": NUMBER, "invoiceDate": "2026-03-02", "dueDate": "2026-04-01", "currency": "SEK"},
    "totals": {"subtotal": 1000, "vatAmount": 250, "total": 1250},
    "lineItems": [{"description": "Abonnemang", "quantity": 1, "unitPrice": 1000, "lineTotal": 1000, "vatRate": 25, "accountSuggestion": "6200"}],
  }
  await session.execute(
    text("""
      INSERT INTO invoice_inbox_items (id, company_id, user_id, document_id, status, source, extracted_data, matched_supplier_id)
      VALUES (:id, :c, :u, :d, 'received', 'email', CAST(:reading AS jsonb), :supplier)
    """),
    {"id": item_id, "c": s.company_id, "u": s.user_id, "d": document_id, "reading": json.dumps(reading), "supplier": s.wrong},
  )
  return item_id


def body(supplier_id: UUID, number: str = NUMBER) -> dict[str, Any]:
  return {
    "supplier_id": str(supplier_id),
    "supplier_invoice_number": number,
    "invoice_date": "2026-03-02",
    "due_date": "2026-04-01",
    "items": [{"description": "Abonnemang", "amount": 1000, "account_number": "6200", "vat_rate": 0.25}],
  }


def ctx(session: AsyncSession, s: Seed) -> OperationContext:
  return OperationContext(session=session, company_id=s.company_id, user_id=s.user_id, log=log)


async def convert(session: AsyncSession, s: Seed, item: UUID, supplier_id: UUID) -> inbox_convert.ConvertOutcome:
  context = inbox_convert.OperationContext(session=session, company_id=s.company_id, user_id=s.user_id, log=log)
  parsed = CreateSupplierInvoiceSchema.model_validate(body(supplier_id))
  return await run_with_actor(
    A_PERSON, lambda: inbox_convert.convert_inbox_item_to_supplier_invoice(context, str(item), parsed, emit=_emit_nothing)
  )


async def register(session: AsyncSession, s: Seed, supplier_id: UUID, document_id: UUID, number: str = NUMBER) -> CreateSupplierInvoiceResult:
  """POST /supplier-invoices with the document, at the service."""
  payload = {**body(supplier_id, number), "document_id": str(document_id)}
  return await run_with_actor(A_PERSON, lambda: create_supplier_invoice(session, s.company_id, s.user_id, log, payload))


async def invoice_row(session: AsyncSession, invoice_id: Any) -> dict[str, Any]:
  row = await session.execute(
    text("SELECT supplier_id, status, document_id, registration_journal_entry_id FROM supplier_invoices WHERE id = CAST(CAST(:id AS text) AS uuid)"),
    {"id": str(invoice_id)},
  )
  return dict(row.mappings().one())


async def document_row(session: AsyncSession, document_id: UUID) -> dict[str, Any]:
  row = await session.execute(text("SELECT id, journal_entry_id, sha256_hash FROM document_attachments WHERE id = :id"), {"id": document_id})
  return dict(row.mappings().one())


async def registered_on_the_wrong_supplier_and_credited(session: AsyncSession, s: Seed) -> Credited:
  """Registered from the item on the wrong supplier, then credited: where the reported case stood."""
  document_id = await document(session, s)
  item = await inbox_item(session, s, document_id)
  first = await convert(session, s, item, s.wrong)
  assert first.ok and first.data is not None, first
  wrong_invoice = str(first.data["invoice"]["id"])

  # Before the credit the invoice stands: the item and the document are its.
  twice = await convert(session, s, item, s.right)
  assert (twice.ok, twice.code) == (False, "INBOX_ITEM_ALREADY_CONVERTED")
  assert (await register(session, s, s.right, document_id)).ok is False

  credited = await run_with_actor(A_PERSON, lambda: credit_supplier_invoice(ctx(session, s), wrong_invoice, {}, emit=_emit_nothing))
  assert credited.ok, credited
  row = await invoice_row(session, wrong_invoice)
  assert row["status"] == "credited"
  return Credited(document_id, item, wrong_invoice, row["registration_journal_entry_id"])


async def holds_its_own_copy(session: AsyncSession, registered: dict[str, Any], original: Credited) -> None:
  """The original never moved; the new verifikat holds a row of its own with the same bytes."""
  source = await document_row(session, original.document_id)
  assert source["journal_entry_id"] == original.wrong_entry
  assert registered["document_id"] != original.document_id
  copy = await document_row(session, registered["document_id"])
  assert copy["journal_entry_id"] == registered["registration_journal_entry_id"]
  assert copy["sha256_hash"] == source["sha256_hash"]


async def test_before_the_credit_the_item_and_the_document_are_refused(session: AsyncSession) -> None:
  """The scenario's setup on its own: it holds at both pins, so the xfail cases below fail on the release only."""
  await registered_on_the_wrong_supplier_and_credited(session, await seed(session))


class TestACreditedInvoiceReleasesItsUnderlag:
  @pytest.mark.needs_stub("api.mcp.service.execute_gnubok_tool")
  async def test_the_agent_registers_the_item_again_on_the_right_supplier_the_credited_verifikat_keeps_the_document_the_new_one_gets_a_copy(
    self, session: AsyncSession
  ) -> None:
    s = await seed(session)
    credited = await registered_on_the_wrong_supplier_and_credited(session, s)

    staged = await execute_gnubok_tool(
      session,
      "gnubok_create_supplier_invoice_from_inbox",
      {"inbox_item_id": str(credited.item), "supplier_id_override": str(s.right), "__keyScopes": []},
      str(s.company_id),
      str(s.user_id),
      {"type": "api_key"},
    )
    assert staged["preview"]["registers_again"]["credited_supplier_invoice_id"] == credited.wrong_invoice

    operation = (await session.execute(text("SELECT * FROM pending_operations WHERE id = :id"), {"id": staged["operation_id"]})).mappings().one()
    approved = await run_with_actor(
      A_PERSON,
      lambda: commit_pending_operation(session, s.user_id, s.company_id, dict(operation), commit_method="user_accept", actor={"type": "user"}),
    )
    assert approved["status"] == "committed", approved

    again = await scalar(session, "SELECT created_supplier_invoice_id FROM invoice_inbox_items WHERE id = :id", id=credited.item)
    assert str(again) != credited.wrong_invoice
    registered = await invoice_row(session, again)
    assert (registered["supplier_id"], registered["status"]) == (s.right, "registered")
    await holds_its_own_copy(session, registered, credited)

    # Undoing the credit now would book the purchase twice.
    undo: OperationOutcome = await run_with_actor(A_PERSON, lambda: uncredit_supplier_invoice(ctx(session, s), credited.wrong_invoice))
    assert (undo.ok, undo.code) == (False, "SI_UNCREDIT_REGISTERED_AGAIN")
    assert str(undo.details["supplier_invoice_id"]) == str(again)
    assert (await invoice_row(session, credited.wrong_invoice))["status"] == "credited"

  @AWAITS_THE_RELEASE
  async def test_a_person_registers_the_document_again_the_same_copy_and_no_second_invoice_holds_the_original(self, session: AsyncSession) -> None:
    s = await seed(session)
    credited = await registered_on_the_wrong_supplier_and_credited(session, s)

    created = await register(session, s, s.right, credited.document_id)
    assert created.ok and created.invoice is not None, created
    registered = await invoice_row(session, created.invoice["id"])
    assert registered["supplier_id"] == s.right
    await holds_its_own_copy(session, registered, credited)

    # Registered again, the underlag is held again: a third registration from the original is refused, the new
    # invoice named as its holder.
    third = await register(session, s, s.right, credited.document_id, "F-2042")
    assert third.ok is False
    assert third.details["reason"] == "document_already_used"

  @AWAITS_THE_RELEASE
  async def test_a_kreditfaktura_whose_verifikat_was_reversed_by_hand_releases_nothing_the_registration_books_the_purchase_again(
    self, session: AsyncSession
  ) -> None:
    s = await seed(session)
    credited = await registered_on_the_wrong_supplier_and_credited(session, s)
    credit_entry = await scalar(
      session,
      "SELECT registration_journal_entry_id FROM supplier_invoices WHERE credited_invoice_id = CAST(CAST(:id AS text) AS uuid) AND is_credit_note",
      id=credited.wrong_invoice,
    )
    await run_with_actor(A_PERSON, lambda: reverse_entry(session, s.company_id, s.user_id, str(credit_entry)))

    via_item = await convert(session, s, credited.item, s.right)
    assert (via_item.ok, via_item.code) == (False, "INBOX_ITEM_ALREADY_CONVERTED")
    via_document = await register(session, s, s.right, credited.document_id)
    assert via_document.ok is False
    assert via_document.details["reason"] == "document_unavailable"
    assert await scalar(session, "SELECT count(*) FROM supplier_invoices WHERE supplier_id = :s", s=s.right) == 0
