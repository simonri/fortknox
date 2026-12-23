"""Port of tests/pg/bank-reconciliation-floor-and-window.pg.test.ts: the bank status and the bank list read one floor
and one window.

account_ib_floor is the opening-balance floor of every balance: the latest posted opening_balance verifikat dated on a
fiscal year's first day, skipping a date whose IB entries cancel on the account. The status took the latest verifikat
labelled opening_balance on any date, so a payment an import labelled opening_balance dropped months of movement from
both sides. A linked row counts once, in the window of its verifikat: the status and the list read the same anchor."""

from decimal import Decimal
from uuid import UUID

import pytest
from api.reconciliation.gl_balance import OpeningBalanceFloor, find_opening_balance_floor
from api.tests.fixtures.pg import as_user
from api.tests.reconciliation.bank_books import Books, matches, open_books
from api.tests.reconciliation.rows import L
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

YEAR = {"window_from": "2026-01-01", "window_to": "2026-12-31"}


async def books(session: AsyncSession) -> Books:
  return await open_books(session, years=(2025, 2026))


async def opening(b: Books, on: str, amount: Decimal | int | str) -> UUID:
  """An opening_balance verifikat on 1930 against 2099."""
  value = Decimal(amount)
  bank, equity = (
    (L("1930", debit_amount=value), L("2099", credit_amount=value)) if value > 0 else (L("1930", credit_amount=-value), L("2099", debit_amount=-value))
  )
  return await b.verifikat(on, (bank, equity), source_type="opening_balance")


async def floor(b: Books, through: str = "2026-12-31") -> OpeningBalanceFloor | None:
  async with as_user(b.session, b.reader):
    return await find_opening_balance_floor(b.session, b.company_id, "1930", through)


class TestTheOpeningBalanceFloor:
  async def test_a_verifikat_labelled_opening_balance_in_mid_year_floors_nothing(self, session: AsyncSession) -> None:
    b = await books(session)
    await b.on_bank("2026-02-10", 1000)
    february = await b.bank_row("2026-02-10", 1000)
    await b.on_bank("2026-06-15", 200, source_type="opening_balance")
    june = await b.bank_row("2026-06-15", 200)

    assert await floor(b) is None
    assert (await b.facts("2026-01-01", "2026-12-31"))["ib_floor"] is None
    matches(await b.status("2026-01-01", "2026-12-31"), gl_1930_balance=1200, bank_transaction_count=2, difference=0)
    assert {str(february), str(june)} <= {i["item_id"] for i in (await b.items(**YEAR))["items"]}

  async def test_a_date_whose_ib_entries_cancel_on_the_account_is_skipped_and_the_earlier_years_count(self, session: AsyncSession) -> None:
    b = await books(session)
    await b.on_bank("2025-05-01", 700)
    await b.bank_row("2025-05-01", 700)
    await opening(b, "2026-01-01", 300)
    await opening(b, "2026-01-01", -300)

    assert await floor(b) is None
    assert (await b.facts(None, "2026-12-31"))["ib_floor"] is None
    matches(await b.status(None, "2026-12-31"), gl_1930_balance=700, bank_transaction_count=1)

  async def test_walks_past_a_cancelling_date_to_the_latest_real_ib_below_it(self, session: AsyncSession) -> None:
    b = await books(session)
    real = await opening(b, "2025-01-01", "1200.5")
    await opening(b, "2026-01-01", 4000)
    await opening(b, "2026-01-01", -4000)

    assert await floor(b) == OpeningBalanceFloor(date="2025-01-01", amount=Decimal("1200.5"), entry_ids=[str(real)])

  async def test_one_ib_verifikat_is_a_floor_even_when_it_nets_to_zero_on_the_account(self, session: AsyncSession) -> None:
    b = await books(session)
    lone = await b.verifikat("2026-01-01", (L("1930", debit_amount=100), L("1930", credit_amount=100)), source_type="opening_balance")

    assert await floor(b) == OpeningBalanceFloor(date="2026-01-01", amount=Decimal(0), entry_ids=[str(lone)])

  async def test_two_ib_verifikat_on_one_date_that_do_not_cancel_floor_together_on_their_sum(self, session: AsyncSession) -> None:
    b = await books(session)
    first = await opening(b, "2026-01-01", 500)
    second = await opening(b, "2026-01-01", "-499.99")

    found = await floor(b)
    assert found is not None
    assert (found.date, found.amount, sorted(found.entry_ids)) == ("2026-01-01", Decimal("0.01"), sorted([str(first), str(second)]))

  async def test_a_real_ib_floors_the_status_and_the_list_alike_and_names_its_amount_and_verifikat(self, session: AsyncSession) -> None:
    b = await books(session)
    await b.on_bank("2025-05-01", 700)
    before = await b.bank_row("2025-12-01", 700)
    ib = await opening(b, "2026-01-01", 700)
    after = await b.bank_row("2026-02-01", 50)

    assert await floor(b) == OpeningBalanceFloor(date="2026-01-01", amount=Decimal(700), entry_ids=[str(ib)])
    assert await floor(b, "2025-12-31") is None
    matches(await b.facts("2025-01-01", "2026-12-31"), ib_floor="2026-01-01", effective_from="2026-01-01")
    matches(await b.status("2025-01-01", "2026-12-31"), bank_transaction_count=1)

    ids = [i["item_id"] for i in (await b.items(window_from="2025-01-01", window_to="2026-12-31"))["items"]]
    assert str(after) in ids
    assert str(before) not in ids

  async def test_a_floor_before_the_window_is_no_floor_of_the_window(self, session: AsyncSession) -> None:
    b = await books(session)
    await opening(b, "2026-01-01", 700)
    matches(await b.facts("2026-03-01", "2026-03-31"), ib_floor=None, effective_from="2026-03-01")


class TestALinkedRowCountsOnceInTheWindowOfItsVerifikat:
  async def test_a_row_with_a_pointer_and_a_later_residual_link_is_in_april_in_the_status_and_in_the_list(self, session: AsyncSession) -> None:
    b = await books(session)
    main = await b.on_bank("2026-03-20", 1000)
    residual = await b.verifikat("2026-04-02", (L("1930", debit_amount=5), L("3740", credit_amount=5)))
    tx = await b.bank_row("2026-03-20", 1000, entry=main)
    await session.execute(text("UPDATE transactions SET is_business = true WHERE id = :t"), {"t": tx})
    await b.junction(tx, residual, 5, role="other")

    async def counts(from_: str, to: str) -> tuple[int, int]:
      listed = await b.items(bucket="matched", window_from=from_, window_to=to)
      return (await b.status(from_, to))["bank_transaction_count"], listed["total_count"]

    assert await counts("2026-03-01", "2026-03-31") == (0, 0)
    assert await counts("2026-04-01", "2026-04-30") == (1, 1)
