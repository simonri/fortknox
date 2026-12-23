"""record_kontantmetod_cutoff_link, the Python port of the RPC of 20261018131100: the marker and the invoice link in
one savepoint, its refusals and the marker guard taking both back; and the two small ports the cut-off reads
(written-off-as-of.ts, kontantmetod-cutoff-texts.ts)."""

from datetime import date
from uuid import uuid4

import pytest
from api.bookkeeping.kontantmetod_cutoff import legacy_kontantmetod_vandning_warning, record_kontantmetod_cutoff_link
from api.bookkeeping.written_off_as_of import invoices_written_off_as_of
from api.tests.fixtures.kontantmetod_carry import (
  carry_customer_invoice,
  insert_customer_invoice,
  insert_supplier_invoice,
  post_carry,
  record_link,
  seed_cash_company,
)
from api.tests.fixtures.pg import scalar
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.mark.asyncio
class TestRecordKontantmetodCutoffLink:
  async def test_writes_the_marker_and_the_link_of_a_customer_invoice(self, session: AsyncSession) -> None:
    c = await seed_cash_company(session)
    invoice = await insert_customer_invoice(session, c)
    carry = await post_carry(session, c)
    result = await record_link(session, c, journal_entry_id=carry, invoice_id=invoice)
    marker = await scalar(session, "SELECT id FROM kontantmetod_cutoff_entries WHERE invoice_id = :i AND kind = 'receivable_invoice'", i=invoice)
    assert result == {"ok": True, "marker_id": str(marker), "kind": "receivable_invoice", "journal_entry_id": str(carry)}
    assert await scalar(session, "SELECT journal_entry_id FROM invoices WHERE id = :i", i=invoice) == carry

  async def test_links_a_supplier_invoice_through_its_registration_verifikat(self, session: AsyncSession) -> None:
    c = await seed_cash_company(session)
    invoice = await insert_supplier_invoice(session, c)
    carry = await post_carry(session, c, supplier=True)
    result = await record_link(session, c, journal_entry_id=carry, supplier_invoice_id=invoice)
    assert (result["ok"], result["kind"]) == (True, "payable_invoice")
    assert await scalar(session, "SELECT registration_journal_entry_id FROM supplier_invoices WHERE id = :i", i=invoice) == carry

  async def test_a_second_carry_is_told_the_invoice_is_linked_and_writes_no_marker(self, session: AsyncSession) -> None:
    c = await seed_cash_company(session)
    invoice = await insert_customer_invoice(session, c)
    first = await carry_customer_invoice(session, c, invoice)
    second = await post_carry(session, c)
    result = await record_link(session, c, journal_entry_id=second, invoice_id=invoice)
    assert result == {"ok": False, "code": "CUTOFF_INVOICE_ALREADY_LINKED", "details": {"journal_entry_id": str(first)}}
    assert await scalar(session, "SELECT count(*) FROM kontantmetod_cutoff_entries WHERE journal_entry_id = :e", e=second) == 0

  async def test_refuses_both_sides_or_neither(self, session: AsyncSession) -> None:
    c = await seed_cash_company(session)
    invalid = {"ok": False, "code": "CUTOFF_LINK_INVALID_INPUT"}
    assert await record_link(session, c, journal_entry_id=uuid4()) == invalid
    assert await record_link(session, c, journal_entry_id=uuid4(), invoice_id=uuid4(), supplier_invoice_id=uuid4()) == invalid

  async def test_does_not_find_another_companys_invoice(self, session: AsyncSession) -> None:
    c, other = await seed_cash_company(session), await seed_cash_company(session)
    invoice = await insert_customer_invoice(session, other)
    result = await record_link(session, c, journal_entry_id=await post_carry(session, c), invoice_id=invoice)
    assert result == {"ok": False, "code": "CUTOFF_INVOICE_NOT_FOUND"}

  async def test_a_verifikat_the_marker_guard_refuses_leaves_neither_marker_nor_link(self, session: AsyncSession) -> None:
    c = await seed_cash_company(session)
    invoice = await insert_customer_invoice(session, c)
    not_a_carry = await post_carry(session, c, source_type="manual", source_id=None)
    with pytest.raises(DBAPIError):
      await record_kontantmetod_cutoff_link(session, c.company_id, c.fiscal_period_id, not_a_carry, invoice)
    assert await scalar(session, "SELECT journal_entry_id FROM invoices WHERE id = :i", i=invoice) is None
    assert await scalar(session, "SELECT count(*) FROM kontantmetod_cutoff_entries WHERE invoice_id = :i", i=invoice) == 0

  async def test_a_link_the_database_swallows_takes_the_marker_with_it(self, session: AsyncSession) -> None:
    c = await seed_cash_company(session)
    invoice = await insert_customer_invoice(session, c)
    carry = await post_carry(session, c)
    await session.execute(text("CREATE FUNCTION swallow_update() RETURNS trigger LANGUAGE plpgsql AS 'BEGIN RETURN NULL; END'"))
    await session.execute(text("CREATE TRIGGER a_swallow_update BEFORE UPDATE ON invoices FOR EACH ROW EXECUTE FUNCTION swallow_update()"))
    with pytest.raises(RuntimeError, match="the invoice link could not be written"):
      await record_link(session, c, journal_entry_id=carry, invoice_id=invoice)
    assert await scalar(session, "SELECT count(*) FROM kontantmetod_cutoff_entries WHERE invoice_id = :i", i=invoice) == 0


@pytest.mark.asyncio
async def test_an_annulled_write_off_counts_until_the_day_it_was_annulled(session: AsyncSession) -> None:
  c = await seed_cash_company(session)
  invoice = await insert_customer_invoice(session, c)
  # The write-off's own guards (its verifikat, its evidence) are not what this case is about.
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  decision = uuid4()
  for row_id, kind, day, reverses in ((decision, "confirmed", date(2026, 11, 15), None), (uuid4(), "annulled", date(2027, 1, 10), decision)):
    await session.execute(
      text("""
        INSERT INTO invoice_write_offs (id, company_id, invoice_id, kind, entry_date, amount, net_amount, vat_amount, evidence_document_id, reason, reverses_id,
                                        journal_entry_id)
        VALUES (:id, :c, :i, :kind, :d, 1250, 1000, 250, gen_random_uuid(), 'Konkurs', :r, gen_random_uuid())
      """),
      {"id": row_id, "c": c.company_id, "i": invoice, "kind": kind, "d": day, "r": reverses},
    )
  answers = {day: await invoices_written_off_as_of(session, c.company_id, day) for day in ("2026-11-14", "2026-11-15", "2026-12-31", "2027-01-10")}
  assert answers == {"2026-11-14": set(), "2026-11-15": {str(invoice)}, "2026-12-31": {str(invoice)}, "2027-01-10": set()}


def test_the_legacy_vandning_warning_names_each_year_end_once_in_order() -> None:
  assert legacy_kontantmetod_vandning_warning([]) is None
  warning = legacy_kontantmetod_vandning_warning(["2025-12-31", "2024-12-31", "2025-12-31"])
  assert warning is not None
  assert warning.startswith("Räkenskapsår som slutade 2024-12-31, 2025-12-31 stängdes med en äldre kontantmetodavgränsning med vändning. ")
