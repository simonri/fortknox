"""Port of src/lib/operations/__tests__/inbox-pair-guard.test.ts (7 cases), on real rows: one vendor mail, its invoice and its
receipt (the case reported on 2026-10-15: each booked as an utlägg)."""

from datetime import date
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from api.agent import inbox_pair_guard
from api.agent.inbox_pair_guard import pair_already_booked_messages, pair_sibling_already_booked, refuse_when_pair_booked
from api.tests.fixtures.pg import Seeded, insert_document, insert_posted_journal_entry, scalar, seed_company
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INVOICE_READ: dict[str, Any] = {
  "documentKind": "supplier_invoice",
  "supplier": {"name": "Anthropic, PBC"},
  "invoice": {"invoiceNumber": "ANTH-2026-1015", "invoiceDate": "2026-10-15", "dueDate": "2026-10-15", "currency": "SEK"},
  "totals": {"total": 1879.2},
}
RECEIPT_READ = {**INVOICE_READ, "documentKind": "receipt", "payment": {"method": "card", "cardLast4": "4242"}}


class Mail:
  def __init__(self, session: AsyncSession, seeded: Seeded) -> None:
    self.session, self.seeded = session, seeded

  async def item(self, reading: dict[str, Any], *, document_on: Any = None, **columns: Any) -> str:
    row = {
      "id": uuid4(),
      "company_id": self.seeded.company_id,
      "user_id": self.seeded.user_id,
      "status": "received",
      "source": "email",
      "document_id": await insert_document(self.session, self.seeded, document_on),
      "resend_email_id": "mail-anthropic",
      "extracted_data": reading,
      **columns,
    }
    statement = text(f"INSERT INTO invoice_inbox_items ({', '.join(row)}) VALUES ({', '.join(f':{k}' for k in row)})")
    await self.session.execute(statement.bindparams(bindparam("extracted_data", type_=JSONB)), row)
    return str(row["id"])

  async def a66(self) -> Any:
    return await insert_posted_journal_entry(self.session, self.seeded, voucher_number=66, entry_date=date(2026, 10, 15))

  async def found(self, item: str) -> Any:
    return await pair_sibling_already_booked(self.session, self.seeded.company_id, item)


@pytest_asyncio.fixture
async def mail(session: AsyncSession) -> Mail:
  return Mail(session, await seed_company(session))


class TestPairSiblingAlreadyBooked:
  async def test_the_receipt_booked_as_an_utlagg_the_invoice_of_the_same_mail_is_refused_naming_a66(self, mail: Mail) -> None:
    entry = await mail.a66()
    invoice, receipt = await mail.item(INVOICE_READ), await mail.item(RECEIPT_READ, created_journal_entry_id=entry)
    assert await mail.found(invoice) == {
      "sibling_item_id": receipt,
      "sibling_kind": "receipt",
      "journal_entry_id": str(entry),
      "voucher": "A66",
      "supplier_invoice_id": None,
    }

  async def test_the_invoice_booked_first_the_receipt_of_the_same_mail_is_refused_the_same_way(self, mail: Mail) -> None:
    invoice = await mail.item(INVOICE_READ, created_journal_entry_id=await mail.a66())
    found = await mail.found(await mail.item(RECEIPT_READ))
    assert (found["sibling_item_id"], found["sibling_kind"], found["voucher"]) == (invoice, "invoice", "A66")

  async def test_the_invoice_held_by_a_verifikat_with_no_stamp_the_receipt_is_refused_the_same_way(self, mail: Mail) -> None:
    entry = await mail.a66()
    invoice = await mail.item(INVOICE_READ, document_on=entry)
    found = await mail.found(await mail.item(RECEIPT_READ))
    assert found == {"sibling_item_id": invoice, "sibling_kind": "invoice", "journal_entry_id": str(entry), "voucher": "A66", "supplier_invoice_id": None}

  async def test_a_receipt_whose_invoice_is_registered_still_unpaid_is_refused_the_payment_books_it(self, mail: Mail) -> None:
    ids = {"c": mail.seeded.company_id, "u": mail.seeded.user_id}
    supplier = await scalar(mail.session, "INSERT INTO suppliers (company_id, user_id, name) VALUES (:c, :u, 'Anthropic') RETURNING id", **ids)
    registered = await scalar(
      mail.session,
      """INSERT INTO supplier_invoices (company_id, user_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, status)
         VALUES (:c, :u, :s, 1, 'ANTH-2026-1015', DATE '2026-10-15', DATE '2026-10-15', 'registered') RETURNING id""",
      s=supplier,
      **ids,
    )
    invoice = await mail.item(INVOICE_READ, created_supplier_invoice_id=registered)
    found = await mail.found(await mail.item(RECEIPT_READ))
    assert (found["sibling_item_id"], found["supplier_invoice_id"], found["voucher"]) == (invoice, str(registered), None)
    assert "registrerad som leverantörsfaktura" in pair_already_booked_messages(found)[0]

  async def test_refuses_nothing_for_an_item_alone_or_the_first_half_of_a_pair_still_open(self, mail: Mail) -> None:
    invoice = await mail.item(INVOICE_READ)
    assert await mail.found(invoice) is None
    await mail.item(RECEIPT_READ)
    assert await mail.found(invoice) is None

  async def test_refuses_nothing_when_the_booked_half_is_another_amount(self, mail: Mail) -> None:
    invoice = await mail.item(INVOICE_READ)
    await mail.item({**RECEIPT_READ, "totals": {"total": 551.56}}, created_journal_entry_id=await mail.a66())
    assert await mail.found(invoice) is None

  async def test_a_pairing_that_cannot_be_read_refuses_nothing(self, mail: Mail, monkeypatch: pytest.MonkeyPatch) -> None:
    invoice = await mail.item(INVOICE_READ)
    await mail.item(RECEIPT_READ, created_journal_entry_id=await mail.a66())

    async def fails(session: AsyncSession, *_: Any, **__: Any) -> Any:
      await session.execute(text("SELECT boom"))

    monkeypatch.setattr(inbox_pair_guard, "read_inbox_pairings", fails)
    assert await mail.found(invoice) is None
    # The transaction survives the failed read.
    assert await scalar(mail.session, "SELECT 1") == 1


class TestRefuseWhenPairBooked:
  async def test_answers_the_structured_code_with_the_swedish_sentence_naming_the_verifikat(self, mail: Mail) -> None:
    entry = await mail.a66()
    invoice = await mail.item(INVOICE_READ)
    await mail.item(RECEIPT_READ, created_journal_entry_id=entry)
    refusal = await refuse_when_pair_booked(mail.session, mail.seeded.company_id, invoice)
    assert refusal is not None
    assert (refusal["ok"], refusal["code"]) == (False, "INBOX_ITEM_PAIR_ALREADY_BOOKED")
    assert (refusal["details"]["inbox_item_id"], refusal["details"]["journal_entry_id"]) == (invoice, str(entry))
    assert refusal["message_sv"] == (
      "Kvittot från samma köp är redan bokfört på verifikat A66. Lägg till det här underlaget där i stället, så bokförs köpet inte två gånger."
    )
    assert "voucher A66" in refusal["message_en"]
