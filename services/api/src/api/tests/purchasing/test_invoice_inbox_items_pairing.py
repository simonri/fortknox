"""Port of src/extensions/general/invoice-inbox/__tests__/items-pairing.test.ts (13 cases, new at f55bc8614): GET /items
says which invoice and receipt of one arrival are one purchase, which open half is a booking's companion, whether a card
number read off a receipt is one of the company's own, and which items are pages of one supplier invoice.

The TS queued Supabase rows; here every row is inserted and the pairing runs for real. The two "cannot be read" cases take
the table the read names away."""

import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.agent import inbox_pairings
from api.models.user import User
from api.tests.banking.conftest import insert_cash_account, insert_document, insert_inbox_item, insert_transaction, replica
from api.tests.banking.match_fakes import insert_supplier_invoice
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.purchasing.inbox_harness import body_of, make_ctx, make_request, route
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INVOICE_READ: dict[str, Any] = {
  "documentKind": "supplier_invoice",
  "supplier": {"name": "X Corp."},
  "invoice": {"invoiceNumber": "J0LVRPBD-0003", "invoiceDate": "2026-10-03", "dueDate": "2026-10-03", "currency": "SEK"},
  "totals": {"total": 83},
}
RECEIPT_READ: dict[str, Any] = {
  "documentKind": "receipt",
  "supplier": {"name": "X Corp."},
  "invoice": {"invoiceNumber": "J0LVRPBD-0003", "invoiceDate": "2026-10-03", "currency": "SEK"},
  "totals": {"total": 83},
  "payment": {"method": "card", "cardLast4": "3667"},
}
PAIRED = "invoice_number"


class Inbox:
  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company, user

  async def item(self, reading: dict[str, Any] | None = None, **columns: Any) -> str:
    document = await insert_document(self.session, self.company, self.user.id)
    values = {"source": "email", "document_id": document, "extracted_data": json.dumps(reading) if reading is not None else None, **columns}
    async with replica(self.session):
      return str(await insert_inbox_item(self.session, self.company, self.user.id, **values))

  async def invoice(self, **columns: Any) -> str:
    return await self.item(INVOICE_READ, **{"resend_email_id": "mail-x", "resend_attachment_id": "att-i", **columns})

  async def receipt(self, reading: dict[str, Any] = RECEIPT_READ, **columns: Any) -> str:
    return await self.item(reading, **{"resend_email_id": "mail-x", "resend_attachment_id": "att-r", **columns})

  async def supplier_invoice(self, **columns: Any) -> str:
    async with replica(self.session):
      return str(await insert_supplier_invoice(self.session, self.company, self.user.id, **columns))

  async def entry(self, *, locked: bool = False) -> str:
    """The verifikat A12."""
    period = await insert_fiscal_period(self.session, self.user.id, self.company)
    entry_id = uuid4()
    async with replica(self.session):
      if locked:
        await self.session.execute(text("UPDATE fiscal_periods SET locked_at = :at WHERE id = :id"), {"at": datetime(2026, 10, 10, tzinfo=UTC), "id": period})
      await self.session.execute(
        text("""
          INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type, status)
          VALUES (:id, :u, :c, :fp, 12, 'A', '2026-06-15', 'X Corp.', 'manual', 'posted')
        """),
        {"id": entry_id, "u": self.user.id, "c": self.company, "fp": period},
      )
    return str(entry_id)

  async def read(self) -> dict[str, dict[str, Any]]:
    ctx, _, _ = make_ctx(self.session, self.company, self.user.id)
    response = await route("GET", "/items")(make_request("GET", "/items"), ctx)
    assert response.status_code == 200
    return {i["id"]: i for i in body_of(response)["data"]["items"]}


@pytest.fixture
def inbox(session: AsyncSession, company: UUID, user: User) -> Inbox:
  return Inbox(session, company, user)


class TestInvoiceAndReceiptPairs:
  async def test_pairs_the_invoice_and_the_receipt_of_one_mail(self, inbox: Inbox, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[tuple[Any, list[str]]] = []
    real = inbox_pairings.read_arrival_ids

    async def arrivals(session: AsyncSession, company_id: Any, ids: Any) -> Any:
      asked.append((company_id, sorted(ids)))
      return await real(session, company_id, ids)

    monkeypatch.setattr(inbox_pairings, "read_arrival_ids", arrivals)
    invoice, receipt, alone = await inbox.invoice(), await inbox.receipt(), await inbox.item()
    by_id = await inbox.read()
    assert by_id[invoice]["pairing"] == {"role": "invoice", "receipt_item_id": receipt, "basis": PAIRED}
    assert by_id[receipt]["pairing"] == {"role": "receipt", "invoice_item_id": invoice, "basis": PAIRED}
    assert by_id[alone]["pairing"] is None
    # The arrivals of the open invoices and receipts only, in this company.
    assert asked == [(str(inbox.company), sorted([invoice, receipt]))]

  async def test_pairs_through_a_shared_arrival(self, inbox: Inbox) -> None:
    invoice = await inbox.invoice(resend_email_id=None, resend_attachment_id=None)
    receipt = await inbox.receipt(resend_email_id=None, resend_attachment_id=None)
    arrival = uuid4()
    async with replica(inbox.session):
      await inbox.session.execute(
        text("INSERT INTO arrivals (id, company_id, source, source_ref, received_at) VALUES (:id, :c, 'email', 'arr-1', now())"),
        {"id": arrival, "c": inbox.company},
      )
      for item in (invoice, receipt):
        await inbox.session.execute(
          text("INSERT INTO arrival_outputs (company_id, arrival_id, output_kind, output_id, role) VALUES (:c, :a, 'inbox_item', :o, 'attachment')"),
          {"c": inbox.company, "a": arrival, "o": item},
        )
    pairing = (await inbox.read())[receipt]["pairing"]
    assert (pairing["role"], pairing["invoice_item_id"]) == ("receipt", invoice)

  async def test_does_not_pair_a_receipt_from_another_mail(self, inbox: Inbox) -> None:
    invoice = await inbox.invoice()
    await inbox.receipt(resend_email_id="other")
    assert (await inbox.read())[invoice]["pairing"] is None

  async def test_does_not_pair_a_booked_invoice(self, inbox: Inbox) -> None:
    await inbox.invoice(created_supplier_invoice_id=uuid4())
    receipt = await inbox.receipt()
    assert (await inbox.read())[receipt]["pairing"] is None

  async def test_keeps_the_receipt_with_its_invoice_registered_and_still_unpaid_off_the_queue_until_the_payment_is_booked(self, inbox: Inbox) -> None:
    invoice = await inbox.invoice(created_supplier_invoice_id=await inbox.supplier_invoice(status="registered"))
    receipt = await inbox.receipt()
    by_id = await inbox.read()
    assert by_id[invoice]["pairing"] == {"role": "invoice", "receipt_item_id": receipt, "basis": PAIRED}
    assert by_id[receipt]["pairing"] == {"role": "receipt", "invoice_item_id": invoice, "basis": PAIRED}

  async def test_reads_no_supplier_invoice_when_no_open_receipt_could_pair(self, inbox: Inbox, monkeypatch: pytest.MonkeyPatch) -> None:
    await inbox.invoice(created_supplier_invoice_id=await inbox.supplier_invoice(status="registered"))
    statements: list[str] = []
    real = inbox_pairings.repository.fetch

    async def spy(session: AsyncSession, sql: str, params: dict[str, Any] | None = None) -> Any:
      statements.append(sql)
      return await real(session, sql, params)

    monkeypatch.setattr(inbox_pairings.repository, "fetch", spy)
    await inbox.read()
    assert statements
    assert not [s for s in statements if "FROM supplier_invoices" in s]


class TestBookedCompanion:
  """An open half whose other half is booked already."""

  async def test_the_invoice_still_open_its_receipt_booked_the_invoice_is_the_bookings_companion_with_its_verifikat(self, inbox: Inbox) -> None:
    entry = await inbox.entry()
    invoice, receipt = await inbox.invoice(), await inbox.receipt(created_journal_entry_id=entry)
    by_id = await inbox.read()
    assert by_id[invoice]["pairing"] == {
      "role": "booked_companion",
      "booked_item_id": receipt,
      "booked_kind": "receipt",
      "basis": PAIRED,
      "journal_entry_id": entry,
      "voucher": "A12",
      "locked": False,
    }
    # The booked half itself carries nothing.
    assert by_id[receipt]["pairing"] is None

  async def test_the_receipt_still_open_its_invoice_registered_and_paid_the_receipt_rides_on_the_payments_verifikat(self, inbox: Inbox) -> None:
    paid = await inbox.supplier_invoice(status="paid", payment_journal_entry_id=await inbox.entry())
    invoice, receipt = await inbox.invoice(created_supplier_invoice_id=paid), await inbox.receipt()
    pairing = (await inbox.read())[receipt]["pairing"]
    assert {k: pairing[k] for k in ("role", "booked_item_id", "booked_kind", "voucher", "locked")} == {
      "role": "booked_companion",
      "booked_item_id": invoice,
      "booked_kind": "invoice",
      "voucher": "A12",
      "locked": False,
    }

  async def test_says_so_when_the_booked_halfs_verifikat_sits_in_a_locked_period(self, inbox: Inbox) -> None:
    entry = await inbox.entry(locked=True)
    invoice = await inbox.invoice()
    await inbox.receipt(created_journal_entry_id=entry)
    pairing = (await inbox.read())[invoice]["pairing"]
    assert (pairing["role"], pairing["journal_entry_id"], pairing["locked"]) == ("booked_companion", entry, True)

  @pytest.mark.parametrize("why", ["the amounts differ", "the booked half came in another mail", "it is registered and credited"])
  async def test_pairs_nothing_when(self, inbox: Inbox, why: str) -> None:
    if why == "it is registered and credited":
      await inbox.invoice(created_supplier_invoice_id=await inbox.supplier_invoice(status="credited"))
      open_half = await inbox.receipt()
    else:
      entry = await inbox.entry()
      open_half = await inbox.invoice()
      if why == "the amounts differ":
        await inbox.receipt({**RECEIPT_READ, "totals": {"total": 90}}, created_journal_entry_id=entry)
      else:
        await inbox.receipt(created_journal_entry_id=entry, resend_email_id="other")
    assert (await inbox.read())[open_half]["pairing"] is None

  async def test_answers_the_list_without_pairs_when_the_arrivals_cannot_be_read(self, inbox: Inbox) -> None:
    invoice, receipt = await inbox.invoice(), await inbox.receipt()
    await inbox.session.execute(text("ALTER TABLE arrival_outputs RENAME TO arrival_outputs_gone"))
    try:
      by_id = await inbox.read()
    finally:
      await inbox.session.execute(text("ALTER TABLE arrival_outputs_gone RENAME TO arrival_outputs"))
    assert (by_id[invoice]["pairing"], by_id[receipt]["pairing"]) == (None, None)


class TestCardNumberReadOffAReceipt:
  """crm#1534"""

  async def card_read(self, inbox: Inbox, card: str) -> str:
    return await inbox.item({**RECEIPT_READ, "payment": {"method": "card", "cardLast4": card}}, source="upload")

  async def test_says_per_row_whether_the_read_number_is_one_of_the_companys_own_cards_never_snapping_a_near_one(self, inbox: Inbox) -> None:
    # The company's bank rows print K3667 only.
    await insert_transaction(inbox.session, inbox.company, inbox.user.id, description="X CORP. PAID FEATURES K3667")
    known, misread, none = await self.card_read(inbox, "3667"), await self.card_read(inbox, "3664"), await inbox.item(source="upload")
    by_id = await inbox.read()
    assert [by_id[i]["payment_card_known"] for i in (known, misread, none)] == [True, False, None]

  async def test_a_check_that_cannot_be_read_shows_every_number_as_read_and_the_list_still_answers(self, inbox: Inbox) -> None:
    await insert_cash_account(inbox.session, inbox.company, ledger_account="2890", kind="card", card_last4=["3667"])
    known = await self.card_read(inbox, "3667")
    assert (await inbox.read())[known]["payment_card_known"] is True
    await inbox.session.execute(text("ALTER TABLE cash_accounts RENAME COLUMN card_last4 TO card_last4_gone"))
    try:
      by_id = await inbox.read()
    finally:
      await inbox.session.execute(text("ALTER TABLE cash_accounts RENAME COLUMN card_last4_gone TO card_last4"))
    assert by_id[known]["payment_card_known"] is False


class TestPagesOfOneSupplierInvoice:
  async def page(self, inbox: Inbox, total: int | None = None) -> str:
    # A paper invoice photographed a page at a time, uploaded separately: the total is read on one page only.
    reading = {
      "documentKind": "supplier_invoice",
      "supplier": {"name": "Bygg AB"},
      "invoice": {"invoiceNumber": "F1001", "invoiceDate": "2026-09-15", "currency": "SEK"},
      "totals": {"total": total},
    }
    return await inbox.item(reading, source="upload", kind_hint="receipt")

  async def test_names_the_other_page_on_each_open_row_and_the_registered_page_once_it_is_registered(self, inbox: Inbox) -> None:
    p1, p2, alone = await self.page(inbox), await self.page(inbox, 1250), await inbox.item(source="upload")
    by_id = await inbox.read()
    assert by_id[p1]["same_invoice"] == {"item_ids": [p2], "handled_item_id": None}
    assert by_id[p2]["same_invoice"] == {"item_ids": [p1], "handled_item_id": None}
    assert by_id[alone]["same_invoice"] is None

    async with replica(inbox.session):
      await inbox.session.execute(text("UPDATE invoice_inbox_items SET created_supplier_invoice_id = gen_random_uuid() WHERE id = :id"), {"id": p2})
    by_id = await inbox.read()
    assert by_id[p1]["same_invoice"] == {"item_ids": [p2], "handled_item_id": p2}
    assert by_id[p2]["same_invoice"] is None
