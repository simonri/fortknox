"""Port of src/lib/links/__tests__/record-links.test.ts (13 cases) against api.bookkeeping.record_links, on real rows.
Every row has a twin in another company (link_rows.Books), where the TS checked each query's company filter."""

from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.record_links import (
  RECORD_LINK_LIMIT,
  TransactionLinkInput,
  document_ledger_links,
  invoice_links,
  read_skattekonto_row,
  supplier_invoice_links,
  transaction_links,
  verifikat_booked_records,
)
from api.tests.bookkeeping.link_rows import Books, open_books
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

TX, SI, INV, CN, DOC, JE, JE2, SKV, OP = (str(uuid4()) for _ in range(9))


@pytest_asyncio.fixture
async def books(session: AsyncSession) -> Books:
  return await open_books(session)


def bank_row(**over: Any) -> TransactionLinkInput:
  row: TransactionLinkInput = {
    "transaction_id": TX,
    "journal_entry_id": None,
    "invoice_id": None,
    "supplier_invoice_id": None,
    "potential_invoice_id": None,
    "potential_supplier_invoice_id": None,
    "potential_journal_entry_id": None,
    "potential_match_confidence": None,
    "documents": [],
  }
  row.update(over)  # type: ignore[typeddict-item]
  return row


async def put_setoff(books: Books, invoice_id: str, supplier_invoice_id: str, **over: Any) -> str:
  row = {
    "invoice_id": invoice_id,
    "supplier_invoice_id": supplier_invoice_id,
    "party_id": str(uuid4()),
    "amount": 100,
    "setoff_date": "2026-10-20",
    "journal_entry_id": str(uuid4()),
    "invoice_payment_id": str(uuid4()),
    "supplier_invoice_payment_id": str(uuid4()),
  }
  return await books.put("counterparty_setoffs", **{**row, **over})


async def put_reversed_setoff(books: Books, invoice_id: str, supplier_invoice_id: str) -> None:
  """A reversed set-off, which is no tie."""
  reversal = {"reversed_at": "2026-10-21T00:00:00Z", "reversal_journal_entry_id": str(uuid4())}
  await put_setoff(books, invoice_id, supplier_invoice_id, status="reversed", **reversal)


@pytest.mark.asyncio
class TestTransactionLinks:
  async def test_names_each_verifikat_payment_and_underlag_with_its_basis_and_amount_and_the_suggestion_apart(
    self, session: AsyncSession, books: Books
  ) -> None:
    ocr = {"rule_id": "auto_reference", "reference": "4471"}
    await books.put("transactions", TX, journal_entry_id=JE, link_basis="rule_ocr_reference", link_evidence=ocr)
    await books.put("transaction_voucher_links", transaction_id=TX, journal_entry_id=JE2, allocated_amount="600.50", role="bank_line")
    payment = await books.put(
      "invoice_payments",
      transaction_id=TX,
      invoice_id=INV,
      amount=400,
      currency="SEK",
      payment_date="2026-10-28",
      journal_entry_id=JE,
      link_basis="user_confirmed",
    )
    await books.put("document_attachments", DOC, link_basis="user_created")
    links = await transaction_links(
      session,
      books.company,
      bank_row(
        journal_entry_id=JE,
        invoice_id=INV,  # the same tie as the payment row: said once, with the amount
        potential_supplier_invoice_id=SI,
        potential_match_confidence=0.97,
        documents=[{"document_id": DOC, "journal_entry_id": JE, "pinned_to_transaction": False}],
      ),
    )
    assert links == [
      {"relation": "booked_by", "record_ref": f"journal_entry:{JE}", "basis": "rule_ocr_reference", "evidence": ocr, "via": "pointer"},
      {"relation": "booked_by", "record_ref": f"journal_entry:{JE2}", "basis": None, "via": "bank_line", "amount": 600.5},
      {
        "relation": "pays",
        "record_ref": f"invoice:{INV}",
        "basis": "user_confirmed",
        "amount": 400,
        "currency": "SEK",
        "date": "2026-10-28",
        "journal_entry_id": JE,
        "invoice_payment_id": payment,
      },
      {"relation": "underlag", "record_ref": f"document:{DOC}", "basis": "user_created", "via": "verifikat", "journal_entry_id": JE},
      {"relation": "suggested_match", "record_ref": f"supplier_invoice:{SI}", "basis": None, "confidence": 0.97},
    ]

  async def test_reads_a_bounded_number_of_links_the_oldest_first(self, session: AsyncSession, books: Books) -> None:
    for i in range(RECORD_LINK_LIMIT):
      await books.put("transaction_voucher_links", twin=False, transaction_id=TX, journal_entry_id=str(uuid4()), created_at=f"2026-10-02T00:00:{i:02d}Z")
    await books.put("transaction_voucher_links", twin=False, transaction_id=TX, journal_entry_id=JE, created_at="2026-10-01T00:00:00Z")
    links = await transaction_links(session, books.company, bank_row())
    assert len(links) == RECORD_LINK_LIMIT
    assert links[0]["record_ref"] == f"journal_entry:{JE}"

  async def test_an_unbooked_bank_row_with_nothing_tied_to_it_has_no_links(self, session: AsyncSession, books: Books) -> None:
    await books.put("transactions", TX, link_basis=None)
    assert await transaction_links(session, books.company, bank_row()) == []

  async def test_names_the_supplier_invoice_it_pays_by_payment_or_by_pointer(self, session: AsyncSession, books: Books) -> None:
    payment = await books.put("supplier_invoice_payments", transaction_id=TX, supplier_invoice_id=SI, amount=1249)
    links = await transaction_links(session, books.company, bank_row(supplier_invoice_id=SI, invoice_id=INV))
    assert [(link["record_ref"], link.get("via"), link.get("supplier_invoice_payment_id")) for link in links] == [
      (f"invoice:{INV}", "pointer", None),
      (f"supplier_invoice:{SI}", None, payment),
    ]

  async def test_a_pinned_document_is_a_pin_with_no_verifikat_basis(self, session: AsyncSession, books: Books) -> None:
    await books.put("document_attachments", DOC, link_basis="user_created")
    documents = [{"document_id": DOC, "journal_entry_id": None, "pinned_to_transaction": True}]
    links = await transaction_links(session, books.company, bank_row(documents=documents))
    assert links == [{"relation": "underlag", "record_ref": f"document:{DOC}", "basis": None, "via": "pin"}]

  async def test_raises_on_a_failed_read_so_unknown_never_reads_as_no_links(self, session: AsyncSession, books: Books) -> None:
    await session.execute(text("ALTER TABLE transaction_voucher_links RENAME TO transaction_voucher_links_gone"))
    with pytest.raises(DBAPIError):
      await transaction_links(session, books.company, bank_row())


@pytest.mark.asyncio
class TestInvoiceLinks:
  async def test_names_the_booking_each_payment_with_its_amount_the_credit_note_the_quote_underlag_and_set_offs(
    self, session: AsyncSession, books: Books
  ) -> None:
    quote = str(uuid4())
    await books.put("invoices", INV, journal_entry_id=JE, converted_from_id=quote)
    first = await books.put(
      "invoice_payments",
      invoice_id=INV,
      amount=600,
      currency="SEK",
      payment_date="2026-10-01",
      journal_entry_id=JE2,
      transaction_id=TX,
      link_basis="rule_amount_date",
      link_evidence={"score": 0.9},
    )
    second = await books.put(
      "invoice_payments", invoice_id=INV, amount=400, currency="SEK", payment_date="2026-10-15", journal_entry_id=JE2, transaction_id=None
    )
    # A payment on neither a bank row nor a verifikat leads nowhere.
    await books.put("invoice_payments", invoice_id=INV, amount=1, payment_date="2026-10-16")
    await books.put("transactions", TX, invoice_id=INV)  # the bank row's own pointer: same tie as the first payment
    await books.put("invoices", CN, credited_invoice_id=INV)
    await books.put("invoice_underlag", invoice_id=INV, document_id=DOC)
    booked = await put_setoff(books, INV, SI, journal_entry_id=JE2)
    await put_reversed_setoff(books, INV, str(uuid4()))
    assert await invoice_links(session, books.company, INV) == [
      {"relation": "booked_by", "record_ref": f"journal_entry:{JE}", "basis": None},
      {
        "relation": "paid_by",
        "record_ref": f"transaction:{TX}",
        "basis": "rule_amount_date",
        "evidence": {"score": 0.9},
        "amount": 600,
        "currency": "SEK",
        "date": "2026-10-01",
        "journal_entry_id": JE2,
        "invoice_payment_id": first,
      },
      {
        "relation": "paid_by",
        "record_ref": f"journal_entry:{JE2}",
        "basis": None,
        "amount": 400,
        "currency": "SEK",
        "date": "2026-10-15",
        "journal_entry_id": JE2,
        "invoice_payment_id": second,
      },
      {"relation": "credited_by", "record_ref": f"invoice:{CN}", "basis": None},
      {"relation": "converted_from", "record_ref": f"invoice:{quote}", "basis": None},
      {"relation": "underlag", "record_ref": f"document:{DOC}", "basis": None},
      {
        "relation": "set_off_against",
        "record_ref": f"supplier_invoice:{SI}",
        "basis": None,
        "amount": 100,
        "currency": "SEK",
        "date": "2026-10-20",
        "journal_entry_id": JE2,
        "setoff_id": booked,
      },
    ]

  async def test_a_credit_note_names_the_invoice_it_credits_and_the_files_sent_with_it(self, session: AsyncSession, books: Books) -> None:
    await books.put("invoices", CN, credited_invoice_id=INV)
    credited = {"relation": "credits", "record_ref": f"invoice:{INV}", "basis": None}
    assert await invoice_links(session, books.company, CN) == [credited]
    await books.put("invoice_attachments", invoice_id=CN, document_id=DOC)
    assert await invoice_links(session, books.company, CN) == [credited, {"relation": "sent_attachment", "record_ref": f"document:{DOC}", "basis": None}]


@pytest.mark.asyncio
class TestSupplierInvoiceLinks:
  async def test_names_the_registration_payments_document_inbox_item_and_credit_pairing_each_tie_once(self, session: AsyncSession, books: Books) -> None:
    await books.put("supplier_invoices", SI, registration_journal_entry_id=JE, payment_journal_entry_id=JE2, transaction_id=TX, document_id=DOC)
    payment = await books.put(
      "supplier_invoice_payments",
      supplier_invoice_id=SI,
      amount=1249,
      currency="SEK",
      payment_date="2026-10-28",
      journal_entry_id=JE2,
      transaction_id=TX,
      link_basis="agent_proposed_user_approved",
      link_evidence={"pending_operation_id": OP},
    )
    await books.put("transactions", TX, supplier_invoice_id=SI)
    await books.put("supplier_invoices", CN, credited_invoice_id=SI)
    inbox = await books.put("invoice_inbox_items", created_supplier_invoice_id=SI, document_id=DOC)
    assert await supplier_invoice_links(session, books.company, SI) == [
      {"relation": "booked_by", "record_ref": f"journal_entry:{JE}", "basis": None},
      {
        "relation": "paid_by",
        "record_ref": f"transaction:{TX}",
        "basis": "agent_proposed_user_approved",
        "evidence": {"pending_operation_id": OP},
        "amount": 1249,
        "currency": "SEK",
        "date": "2026-10-28",
        "journal_entry_id": JE2,
        "supplier_invoice_payment_id": payment,
      },
      {"relation": "underlag", "record_ref": f"document:{DOC}", "basis": None},
      {"relation": "from_inbox", "record_ref": f"document:{DOC}", "basis": None, "inbox_item_id": inbox},
      {"relation": "credited_by", "record_ref": f"supplier_invoice:{CN}", "basis": None},
    ]

  async def test_a_supplier_credit_note_names_the_invoice_it_credits(self, session: AsyncSession, books: Books) -> None:
    await books.put("supplier_invoices", CN, credited_invoice_id=SI)
    links = await supplier_invoice_links(session, books.company, CN)
    assert links == [{"relation": "credits", "record_ref": f"supplier_invoice:{SI}", "basis": None}]

  async def test_an_inbox_item_without_a_document_leads_back_to_the_invoice_and_a_set_off_to_the_customer_invoice(
    self, session: AsyncSession, books: Books
  ) -> None:
    await books.put("supplier_invoices", SI, payment_journal_entry_id=JE2)
    inbox = await books.put("invoice_inbox_items", created_supplier_invoice_id=SI)
    setoff = await put_setoff(books, INV, SI)
    await put_reversed_setoff(books, str(uuid4()), SI)
    links = await supplier_invoice_links(session, books.company, SI)
    assert [(link["relation"], link["record_ref"]) for link in links] == [
      ("paid_by", f"journal_entry:{JE2}"),
      ("from_inbox", f"supplier_invoice:{SI}"),
      ("set_off_against", f"invoice:{INV}"),
    ]
    assert (links[1].get("inbox_item_id"), links[2].get("setoff_id")) == (inbox, setoff)


SKATTEKONTO_ROW = {
  "dedup_key": "k",
  "transaktionsidentitet": 123456,
  "transaktionsdatum": "2026-10-12",
  "transaktionstext": "Arbetsgivaravgift",
  "belopp_skatteverket": "-29.00",
  "status": "booked",
  "source": "api",
  "imported_at": "2026-10-13T00:00:00Z",
}


@pytest.mark.asyncio
class TestReadSkattekontoRow:
  async def test_returns_the_row_with_its_verifikat_a_split_over_other_verifikat_and_rows_sharing_the_verifikat(
    self, session: AsyncSession, books: Books
  ) -> None:
    settlement = str(uuid4())
    await books.put("skattekonto_transactions", SKV, **SKATTEKONTO_ROW, journal_entry_id=JE)
    sibling = await books.put("skattekonto_transactions", **{**SKATTEKONTO_ROW, "dedup_key": "k2", "transaktionsidentitet": 123457}, journal_entry_id=JE)
    for entry, amount in ((JE, 8), (JE2, -8)):
      await books.put("account_reconciliation_settlements", settlement_id=settlement, journal_entry_id=entry, amount=amount, link_basis="user_confirmed")
    # An undone settlement ties nothing.
    undone = str(uuid4())
    for entry in (JE, str(uuid4())):
      await books.put("account_reconciliation_settlements", settlement_id=undone, journal_entry_id=entry, amount=1, undone_at="2026-11-01T00:00:00Z")

    row = await read_skattekonto_row(session, books.company, SKV)

    assert row is not None
    assert {key: row[key] for key in ("skattekonto_transaction_id", "transaktionsidentitet", "belopp_skatteverket", "belopp_kronofogden")} == {
      "skattekonto_transaction_id": SKV,
      "transaktionsidentitet": 123456,
      "belopp_skatteverket": -29,
      "belopp_kronofogden": None,
    }
    assert (row["is_ignored"], row["journal_entry_id"], row["transaktionsdatum"]) == (False, JE, "2026-10-12")
    assert row["imported_at"] == "2026-10-13T00:00:00+00:00"
    assert "id" not in row
    assert row["links"] == [
      {"relation": "booked_by", "record_ref": f"journal_entry:{JE}", "basis": None, "via": "pointer"},
      {"relation": "settled_with", "record_ref": f"journal_entry:{JE2}", "basis": "user_confirmed", "amount": -8, "settlement_id": settlement},
      {"relation": "shares_verifikat", "record_ref": f"skattekonto_transaction:{sibling}", "basis": None},
    ]

  async def test_an_unlinked_row_names_only_the_verifikat_it_is_suggested_to(self, session: AsyncSession, books: Books) -> None:
    await books.put("skattekonto_transactions", SKV, **SKATTEKONTO_ROW, suggested_journal_entry_id=JE2)
    row = await read_skattekonto_row(session, books.company, SKV)
    assert row is not None
    assert row["links"] == [{"relation": "suggested_match", "record_ref": f"journal_entry:{JE2}", "basis": None}]

  async def test_answers_none_for_a_row_the_company_does_not_hold(self, session: AsyncSession, books: Books) -> None:
    await books.put("skattekonto_transactions", SKV, **SKATTEKONTO_ROW)
    assert await read_skattekonto_row(session, books.other_company, SKV) is None


@pytest.mark.asyncio
class TestDocumentLedgerLinks:
  async def test_reads_the_verifikat_basis_and_the_customer_invoices_that_rest_on_or_were_sent_with_the_document(
    self, session: AsyncSession, books: Books
  ) -> None:
    await books.put("document_attachments", DOC, journal_entry_id=JE, link_basis="import_carried_over", link_evidence={"source_system": "sie"})
    await books.put("invoice_underlag", invoice_id=INV, document_id=DOC)
    await books.put("invoice_attachments", invoice_id=CN, document_id=DOC)
    links = await document_ledger_links(
      session,
      books.company,
      DOC,
      {
        "journal_entry": {"journal_entry_id": JE},
        "transactions": [],
        "inbox_items": [{"inbox_item_id": "inbox-1", "created_journal_entry_id": None, "created_supplier_invoice_id": None, "matched_transaction_id": None}],
        "supplier_invoices": [],
        "expense_claims": [{"expense_claim_id": "ec-1", "journal_entry_id": JE2}],
      },
    )
    assert links == [
      {"relation": "supports", "record_ref": f"journal_entry:{JE}", "basis": "import_carried_over", "evidence": {"source_system": "sie"}},
      {"relation": "underlag_of", "record_ref": f"invoice:{INV}", "basis": None},
      {"relation": "sent_with", "record_ref": f"invoice:{CN}", "basis": None},
      # An inbox item that became nothing yet has no record to open: it is left out.
      {"relation": "expense_claim", "record_ref": f"journal_entry:{JE2}", "basis": None, "expense_claim_id": "ec-1"},
    ]

  async def test_an_inbox_item_leads_to_what_it_became_the_invoice_before_the_verifikat_before_the_bank_row(self, session: AsyncSession, books: Books) -> None:
    became = [(SI, JE, TX), (None, JE, TX), (None, None, TX)]
    links = await document_ledger_links(
      session,
      books.company,
      DOC,
      {
        "journal_entry": None,
        "transactions": [{"transaction_id": TX, "journal_entry_id": None}],
        "inbox_items": [
          {"inbox_item_id": f"inbox-{i}", "created_supplier_invoice_id": si, "created_journal_entry_id": je, "matched_transaction_id": tx}
          for i, (si, je, tx) in enumerate(became)
        ],
        "supplier_invoices": [{"supplier_invoice_id": SI}],
        "expense_claims": [{"expense_claim_id": "ec-1", "journal_entry_id": None}],
      },
    )
    assert [(link["relation"], link["record_ref"]) for link in links] == [
      ("pinned_to", f"transaction:{TX}"),
      ("document_of", f"supplier_invoice:{SI}"),
      ("arrived_as", f"supplier_invoice:{SI}"),
      ("arrived_as", f"journal_entry:{JE}"),
      ("arrived_as", f"transaction:{TX}"),
    ]


@pytest.mark.asyncio
class TestVerifikatBookedRecords:
  async def test_names_the_invoice_supplier_invoice_and_skattekonto_rows_a_verifikat_books_or_pays(self, session: AsyncSession, books: Books) -> None:
    await books.put("invoices", INV, journal_entry_id=JE)
    await books.put("supplier_invoices", SI, registration_journal_entry_id=JE)
    await books.put("supplier_invoices", CN, payment_journal_entry_id=JE)
    await books.put("skattekonto_transactions", SKV, **SKATTEKONTO_ROW, journal_entry_id=JE)
    assert await verifikat_booked_records(session, books.company, JE) == [
      {"relation": "books", "record_ref": f"invoice:{INV}", "basis": None},
      {"relation": "books", "record_ref": f"supplier_invoice:{SI}", "basis": None},
      {"relation": "pays", "record_ref": f"supplier_invoice:{CN}", "basis": None, "via": "pointer"},
      {"relation": "books", "record_ref": f"skattekonto_transaction:{SKV}", "basis": None},
    ]
