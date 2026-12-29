"""One ingående balans per fiscal year (ÅRL 2:4: IB is the previous year's UB; port of
src/lib/import/opening-balance/__tests__/existing.test.ts). assert_no_opening_balance is the question every IB writer asks before
it draws a voucher number; link_opening_balance is the pointer every writer sets."""

from uuid import UUID

import pytest
from api.sie.opening_balance_existing import OPENING_BALANCE_EXISTS_CODE, OpeningBalanceExistsError, assert_no_opening_balance, link_opening_balance
from api.tests.banking.conftest import refuse
from api.tests.reports.conftest import Books, books
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

__all__ = ["books"]  # The company with its 2026.

LINES = (("1930", 100, 0), ("2081", 0, 100))


async def opening(books: Books, **columns: object) -> str:
  return await books.verifikat("2026-01-01", *LINES, source_type="opening_balance", **columns)


async def pointer(books: Books, period_id: UUID) -> tuple[str | None, bool]:
  found = await books.session.execute(text("SELECT opening_balance_entry_id, opening_balances_set FROM fiscal_periods WHERE id = :p"), {"p": period_id})
  entry_id, flagged = found.one()
  return (str(entry_id) if entry_id else None), bool(flagged)


async def refused(books: Books) -> OpeningBalanceExistsError:
  with pytest.raises(OpeningBalanceExistsError) as raised:
    await assert_no_opening_balance(books.session, books.company_id, str(books.period_id))
  assert raised.value.code == OPENING_BALANCE_EXISTS_CODE
  return raised.value


class TestAssertNoOpeningBalance:
  async def test_refuses_a_year_whose_pointer_names_an_ib(self, books: Books) -> None:
    entry_id = await opening(books)
    assert await link_opening_balance(books.session, books.company_id, str(books.period_id), entry_id) is None
    error = await refused(books)
    assert (error.existing.journal_entry_id, error.existing.voucher_label, error.existing.linked) == (entry_id, "A-1", True)
    assert "redan en ingående balans (verifikation A-1)" in str(error)
    assert "gnubok_correct_opening_balances" in str(error)

  async def test_refuses_a_posted_ib_verifikat_that_no_pointer_names(self, books: Books) -> None:
    """Booked as a voucher."""
    entry_id = await opening(books, voucher_number=4)
    error = await refused(books)
    assert (error.existing.journal_entry_id, error.existing.voucher_label, error.existing.linked) == (entry_id, "A-4", False)
    # The correction reads the pointer: without one the message offers only the storno.
    assert "gnubok_correct_opening_balances" not in str(error)

  async def test_passes_a_year_with_no_pointer_and_no_posted_ib(self, books: Books) -> None:
    # Only posted IBs count: a reversed one leaves the year open for a new IB.
    await opening(books, status="reversed")
    await books.verifikat("2026-02-01", *LINES)
    await assert_no_opening_balance(books.session, books.company_id, str(books.period_id))

  async def test_fails_closed_when_the_read_fails(self, books: Books) -> None:
    with pytest.raises(RuntimeError, match="invalid input syntax for type uuid"):
      await assert_no_opening_balance(books.session, books.company_id, "fp-1")


class TestLinkOpeningBalance:
  async def test_sets_the_pointer_and_the_flag_on_the_companys_year(self, books: Books) -> None:
    entry_id = await opening(books)
    assert await pointer(books, books.period_id) == (None, False)
    other = UUID("11111111-1111-4111-8111-111111111111")
    assert await link_opening_balance(books.session, other, str(books.period_id), entry_id) is None
    assert await pointer(books, books.period_id) == (None, False)
    assert await link_opening_balance(books.session, books.company_id, str(books.period_id), entry_id) is None
    assert await pointer(books, books.period_id) == (entry_id, True)

  async def test_returns_the_update_error_for_the_caller_to_report(self, books: Books) -> None:
    entry_id = await opening(books)
    async with refuse(books.session, "fiscal_periods", "UPDATE", "immutable"):
      assert await link_opening_balance(books.session, books.company_id, str(books.period_id), entry_id) == "immutable"
    assert await pointer(books, books.period_id) == (None, False)
