"""Port of src/lib/bookkeeping/__tests__/kontantmetod-carry-guard.test.ts (12 cases): storno and rättelse of a
kontantmetod year-end carry. The engine refuses by name BEFORE any write, where the database
(kontantmetod_carry_on_reversal) would otherwise refuse at the compare-and-set and the user would read "already reversed".

The carry, its marker and the invoice's settlements are rows here (the Books of test_kontantmetod_carries); "before any
write" is the company's verifikat as they were. The payment case that asserted the query's filter has a payment on the
carry's own date and one the day after.
"""

from collections.abc import AsyncIterator
from datetime import date
from typing import Any

import pytest
import pytest_asyncio
from api.bookkeeping import engine
from api.bookkeeping.kontantmetod_carry_guard import KontantmetodCarryRef, find_kontantmetod_carry, kontantmetod_carry_has_settlements
from api.bookkeeping.service import CutoffCarryCorrectionRefusedError, CutoffCarryReversalDateError, KontantmetodCarryHasSettlementsError
from api.bookkeeping.storno_service import correct_entry
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs, insert_accounts
from api.tests.bookkeeping.test_kontantmetod_carries import Books, books, cr, dr, uid  # noqa: F401 (books is the fixture)
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

CARRY_LINES = [dr("1510", 1250), cr("3001", 1000), cr("2611", 250)]


class Carried:
  def __init__(self, seeded: Books) -> None:
    self.books, self.session, self.s = seeded, seeded.session, seeded.s

  async def carry(self, *, source_type: str = "year_end") -> None:
    await self.books.entry(
      "carry-1", CARRY_LINES, source_type=source_type, source_id=None, entry_date=date(2026, 12, 31), description="Kundfaktura F-1: obetald vid bokslut"
    )

  async def verifikat(self) -> list[Any]:
    rows = await self.session.execute(text("SELECT id::text, status FROM journal_entries WHERE company_id = :c ORDER BY id"), {"c": self.s.company_id})
    return list(rows.all())

  async def reverse(self, reversal_date: str | None = None) -> dict[str, Any]:
    return await engine.reverse_entry(self.session, str(self.s.company_id), str(self.s.user_id), uid("carry-1"), reversal_date)

  async def refused(self, error: type[Exception], reversal_date: str | None = None) -> Any:
    before = await self.verifikat()
    with pytest.raises(error) as refusal:
      await self.reverse(reversal_date)
    assert await self.verifikat() == before
    return refusal.value


@pytest_asyncio.fixture
async def carried(books: Books, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Carried]:  # noqa: F811
  fake_engine_owner_stubs(monkeypatch)
  await insert_accounts(books.session, books.s.company_id, books.s.user_id, "1510", "2611", "3001")
  await books.customer_invoice()
  await books.supplier_invoice()
  yield Carried(books)


class TestReverseEntryOnAKontantmetodYearEndCarry:
  async def test_refuses_a_storno_dated_outside_the_carrys_own_date_before_any_write(self, carried: Carried) -> None:
    await carried.carry()
    await carried.books.marker("receivable_invoice", "carry-1", invoice_id="inv-1")
    error = await carried.refused(CutoffCarryReversalDateError, "2027-01-01")
    assert (error.code, error.carryDate, error.reversalDate) == ("CUTOFF_CARRY_REVERSAL_DATE", "2026-12-31", "2027-01-01")

  async def test_refuses_while_the_carried_invoice_has_a_payment_row(self, carried: Carried) -> None:
    await carried.carry()
    await carried.books.marker("receivable_invoice", "carry-1", invoice_id="inv-1")
    await carried.books.customer_payment()
    error = await carried.refused(KontantmetodCarryHasSettlementsError, "2026-12-31")
    assert (error.code, error.invoiceId) == ("KONTANTMETOD_CARRY_HAS_SETTLEMENTS", uid("inv-1"))

  async def test_refuses_while_a_credit_note_with_a_posted_verifikat_credits_the_carried_invoice(self, carried: Carried) -> None:
    await carried.carry()
    await carried.books.marker("receivable_invoice", "carry-1", invoice_id="inv-1")
    await carried.books.entry("je-cn", source_type="credit_note", source_id="cn-1")
    await carried.books.customer_invoice("cn-1", items=[], invoice_number="K-1", credited_invoice_id="inv-1", journal_entry_id="je-cn")
    await carried.refused(KontantmetodCarryHasSettlementsError)

  async def test_lets_a_storno_on_the_carrys_own_date_through(self, carried: Carried) -> None:
    await carried.carry()
    await carried.books.marker("receivable_invoice", "carry-1", invoice_id="inv-1")
    storno = await carried.reverse("2026-12-31")
    assert (storno["reverses_id"], storno["entry_date"], storno["status"]) == (uid("carry-1"), "2026-12-31", "posted")

  async def test_applies_to_the_supplier_side_the_same_way(self, carried: Carried) -> None:
    await carried.carry()
    await carried.books.marker("payable_invoice", "carry-1", supplier_invoice_id="si-1")
    await carried.books.supplier_payment()
    error = await carried.refused(KontantmetodCarryHasSettlementsError)
    assert (error.code, error.invoiceId) == ("KONTANTMETOD_CARRY_HAS_SETTLEMENTS", uid("si-1"))

  async def test_leaves_a_year_end_entry_that_is_not_a_carry_alone(self, carried: Carried) -> None:
    await carried.carry()
    storno = await carried.reverse("2026-12-30")
    assert (storno["reverses_id"], storno["entry_date"]) == (uid("carry-1"), "2026-12-30")

  async def test_never_reads_the_marker_table_for_an_entry_that_is_not_year_end(self, carried: Carried, monkeypatch: pytest.MonkeyPatch) -> None:
    await carried.carry(source_type="manual")
    await carried.books.marker("receivable_invoice", "carry-1", invoice_id="inv-1")

    async def read(*_args: Any) -> None:
      raise AssertionError("the marker table was read")

    monkeypatch.setattr(engine, "find_kontantmetod_carry", read)
    assert (await carried.reverse())["reverses_id"] == uid("carry-1")


class TestCorrectEntryOnAKontantmetodYearEndCarry:
  async def test_refuses_with_cutoff_carry_correction_refused_before_any_write(self, carried: Carried) -> None:
    await carried.carry()
    await carried.books.marker("receivable_invoice", "carry-1", invoice_id="inv-1")
    before = await carried.verifikat()
    lines = [dr("1510", 1000), cr("3001", 800), cr("2611", 200)]
    with pytest.raises(CutoffCarryCorrectionRefusedError) as refusal:
      await correct_entry(carried.session, str(carried.s.company_id), str(carried.s.user_id), uid("carry-1"), lines)
    assert refusal.value.code == "CUTOFF_CARRY_CORRECTION_REFUSED"
    assert await carried.verifikat() == before


def receivable(invoice: str = "inv-1") -> KontantmetodCarryRef:
  return KontantmetodCarryRef("carry-1", "receivable_invoice", uid(invoice), None)


class TestKontantmetodCarryLookups:
  async def test_reads_no_carry_from_a_non_per_invoice_marker(self, carried: Carried) -> None:
    await carried.carry()
    await carried.books.marker("receivable", "carry-1")
    assert await find_kontantmetod_carry(carried.session, carried.s.company_id, uid("carry-1")) is None

  async def test_does_not_count_a_credit_note_whose_verifikat_is_not_posted(self, carried: Carried) -> None:
    await carried.books.entry("je-cn", source_type="credit_note", source_id="cn-1", status="reversed")
    await carried.books.customer_invoice("cn-1", items=[], invoice_number="K-1", credited_invoice_id="inv-1", journal_entry_id="je-cn")
    assert await kontantmetod_carry_has_settlements(carried.session, carried.s.company_id, receivable()) is False

  async def test_fails_open_on_a_read_error_the_database_stays_the_authority(self, carried: Carried) -> None:
    await carried.carry()
    await carried.books.marker("receivable_invoice", "carry-1", invoice_id="inv-1")
    await carried.books.customer_payment()
    for table in ("kontantmetod_cutoff_entries", "invoice_payments"):
      await carried.session.execute(text(f"ALTER TABLE {table} RENAME TO {table}_gone"))
    assert await find_kontantmetod_carry(carried.session, carried.s.company_id, uid("carry-1")) is None
    assert await kontantmetod_carry_has_settlements(carried.session, carried.s.company_id, receivable()) is False

  async def test_counts_only_payments_dated_after_the_carry(self, carried: Carried) -> None:
    payable = KontantmetodCarryRef("carry-2", "payable_invoice", None, uid("si-1"))

    async def held() -> tuple[bool, bool]:
      return (
        await kontantmetod_carry_has_settlements(carried.session, carried.s.company_id, receivable(), "2026-12-31"),
        await kontantmetod_carry_has_settlements(carried.session, carried.s.company_id, payable, "2026-12-31"),
      )

    await carried.books.customer_payment("pay-0", payment_date=date(2026, 12, 31))
    await carried.books.supplier_payment("sp-0", payment_date=date(2026, 12, 31))
    assert await held() == (False, False)
    await carried.books.customer_payment("pay-1", journal_entry_id="je-cash-2", payment_date=date(2027, 1, 1))
    await carried.books.supplier_payment("sp-1", journal_entry_id="je-scash-2", payment_date=date(2027, 1, 1))
    assert await held() == (True, True)
