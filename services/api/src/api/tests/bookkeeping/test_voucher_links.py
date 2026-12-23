"""Port of src/lib/links/__tests__/voucher-links.test.ts (4 cases) against api.bookkeeping.voucher_links, on real rows.
Every row has a twin in another company (link_rows.Books), where the TS checked each query's company filter."""

from uuid import uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.voucher_links import MAX_VOUCHER_LINKS_PER_KIND, VoucherLink, get_voucher_links, to_compact_links
from api.tests.bookkeeping.link_rows import Books, open_books
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

JE, TX1, TX2, DOC, INV, IP, SI, SIP, SET = (str(uuid4()) for _ in range(9))


@pytest_asyncio.fixture
async def books(session: AsyncSession) -> Books:
  return await open_books(session)


@pytest.mark.asyncio
class TestGetVoucherLinks:
  async def test_reads_every_link_of_the_verifikat_company_scoped_with_the_basis_each_recorded(self, session: AsyncSession, books: Books) -> None:
    ocr = {"rule_id": "auto_reference", "reference": "4711", "score": 0.9}
    await books.put("transactions", TX1, journal_entry_id=JE, link_basis="user_created")
    await books.put("transaction_voucher_links", transaction_id=TX2, journal_entry_id=JE, link_basis="user_confirmed")
    await books.put("document_attachments", DOC, journal_entry_id=JE, link_basis="system_derived", link_evidence={"rule_id": "bank_row_document_pin"})
    await books.put("invoice_payments", IP, journal_entry_id=JE, invoice_id=INV, transaction_id=TX1, link_basis="rule_ocr_reference", link_evidence=ocr)
    await books.put("supplier_invoice_payments", SIP, journal_entry_id=JE, supplier_invoice_id=SI)
    await books.put("account_reconciliation_settlements", journal_entry_id=JE, settlement_id=SET, link_basis="client_asserted")
    # An undone settlement no longer links anything; another verifikat's link is not this one's.
    await books.put("account_reconciliation_settlements", journal_entry_id=JE, settlement_id=str(uuid4()), undone_at="2026-11-01T00:00:00Z")
    await books.put("transactions", journal_entry_id=str(uuid4()), link_basis="user_created")

    links = await get_voucher_links(session, books.company, JE)

    assert [(link.kind, link.basis) for link in links] == [
      ("bank_transaction", "user_created"),
      ("bank_transaction", "user_confirmed"),
      ("document", "system_derived"),
      ("invoice_payment", "rule_ocr_reference"),
      ("supplier_invoice_payment", None),
      ("ledger_settlement", "client_asserted"),
    ]
    assert (links[0].transaction_id, links[0].via) == (TX1, "pointer")
    assert (links[1].transaction_id, links[1].via) == (TX2, "voucher_link")
    assert (links[2].document_id, links[2].evidence) == (DOC, {"rule_id": "bank_row_document_pin"})
    assert (links[3].invoice_payment_id, links[3].invoice_id, links[3].transaction_id, links[3].evidence) == (IP, INV, TX1, ocr)
    assert (links[4].supplier_invoice_payment_id, links[4].supplier_invoice_id, links[4].evidence) == (SIP, SI, None)
    assert links[5].settlement_id == SET

  async def test_reads_a_basis_outside_the_vocabulary_as_unknown_never_passing_it_through(self, session: AsyncSession, books: Books) -> None:
    await session.execute(text("ALTER TABLE transactions DROP CONSTRAINT transactions_link_basis_check, DROP CONSTRAINT transactions_link_evidence_check"))
    await books.put("transactions", TX1, journal_entry_id=JE, link_basis="guessed", link_evidence="not-an-object")
    [only] = await get_voucher_links(session, books.company, JE)
    assert (only.kind, only.basis, only.evidence) == ("bank_transaction", None, None)

  async def test_raises_on_a_failed_read_so_a_caller_can_tell_unknown_from_none(self, session: AsyncSession, books: Books) -> None:
    await session.execute(text("ALTER TABLE document_attachments RENAME TO document_attachments_gone"))
    with pytest.raises(DBAPIError):
      await get_voucher_links(session, books.company, JE)

  async def test_reads_at_most_the_cap_of_one_kind_the_oldest_bank_rows_first(self, session: AsyncSession, books: Books) -> None:
    for _ in range(MAX_VOUCHER_LINKS_PER_KIND):
      await books.put("transactions", twin=False, journal_entry_id=JE, date="2026-10-02")
    oldest = await books.put("transactions", twin=False, journal_entry_id=JE, date="2026-10-01")
    links = await get_voucher_links(session, books.company, JE)
    assert len(links) == MAX_VOUCHER_LINKS_PER_KIND
    assert links[0].transaction_id == oldest


class TestToCompactLinks:
  def test_keeps_the_identifiers_a_link_has_its_basis_even_when_none_and_evidence_only_when_recorded(self) -> None:
    link = VoucherLink(
      kind="invoice_payment",
      transaction_id=TX1,
      via=None,
      document_id=None,
      invoice_id=INV,
      invoice_payment_id=IP,
      supplier_invoice_id=None,
      supplier_invoice_payment_id=None,
      settlement_id=None,
      basis=None,
      evidence=None,
    )
    compact = {"kind": "invoice_payment", "transaction_id": TX1, "invoice_id": INV, "invoice_payment_id": IP, "basis": None}
    assert to_compact_links([link]) == [compact]
    recorded = link.model_copy(update={"basis": "rule_amount_date", "evidence": {"score": 0.9}})
    assert to_compact_links([recorded]) == [{**compact, "basis": "rule_amount_date", "evidence": {"score": 0.9}}]
