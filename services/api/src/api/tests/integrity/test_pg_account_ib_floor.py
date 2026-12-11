"""api.common.account_ib_floor, the port of the account_ib_floor RPC (platform, python_service), against real Postgres.

Accounted has no test of its own for the function: bank-bridge-ib-label-off-year-start, bank-reconciliation-floor-and-
window and onboarding-books-summary-rpc reach it through their owners' services (banking, reconciliation, onboarding).
These cases pin each clause of its definition: posted, opening_balance, on a fiscal year's first day, through the
date, the latest date first, a date whose two or more IB verifikat cancel on the account skipped, the account's net
rounded to öre, and RLS's membership filter.
"""

from datetime import date
from decimal import Decimal
from uuid import UUID

import pytest
from api.common.account_ib_floor import AccountIbFloor, account_ib_floor
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  as_user,
  insert_draft_journal_entry,
  insert_fiscal_period,
  insert_lines,
  insert_posted_journal_entry,
  insert_user,
  seed_company,
)
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

Y2026 = date(2026, 1, 1)
Y2027 = date(2027, 1, 1)


PERIOD_2027: dict[UUID, UUID] = {}


async def _company(session: AsyncSession) -> Seeded:
  s = await seed_company(session)
  PERIOD_2027[s.company_id] = await insert_fiscal_period(
    session, s.user_id, s.company_id, period_start=Y2027, period_end=date(2027, 12, 31), name="2027"
  )
  return s


def _period(s: Seeded, on: date) -> UUID:
  return PERIOD_2027[s.company_id] if on.year == 2027 else s.fiscal_period_id


async def _ib(
  session: AsyncSession, s: Seeded, number: int, on: date, amount: str, *, account: str = "1930", status: str = "posted"
) -> UUID:
  lines = (
    (Line(account, debit_amount=amount), Line("2099", credit_amount=amount))
    if Decimal(amount) >= 0
    else (Line(account, credit_amount=str(-Decimal(amount))), Line("2099", debit_amount=str(-Decimal(amount))))
  )
  if status == "draft":
    entry_id = await insert_draft_journal_entry(
      session, s, entry_date=on, source_type="opening_balance", voucher_series="IB", fiscal_period_id=_period(s, on)
    )
    await insert_lines(session, entry_id, lines)
    return entry_id
  return await insert_posted_journal_entry(
    session, s, voucher_number=number, entry_date=on, source_type="opening_balance", voucher_series="IB", lines=lines,
    fiscal_period_id=_period(s, on),
  )


class TestAccountIbFloor:
  async def test_has_no_floor_without_an_ingaende_balans(self, session: AsyncSession) -> None:
    s = await _company(session)
    await insert_posted_journal_entry(session, s, voucher_number=1, entry_date=Y2026)
    assert await account_ib_floor(session, s.company_id, "1930") is None

  async def test_reads_the_ib_on_a_fiscal_years_first_day(self, session: AsyncSession) -> None:
    s = await _company(session)
    entry = await _ib(session, s, 1, Y2026, "1234.565")
    await _ib(session, s, 2, Y2026, "100", account="1910")
    assert await account_ib_floor(session, s.company_id, "1930") == AccountIbFloor(Y2026, Decimal("1234.57"), [entry])

  async def test_takes_the_latest_ib_through_the_date(self, session: AsyncSession) -> None:
    s = await _company(session)
    first = await _ib(session, s, 1, Y2026, "500")
    second = await _ib(session, s, 1, Y2027, "-750.25")
    assert await account_ib_floor(session, s.company_id, "1930") == AccountIbFloor(Y2027, Decimal("-750.25"), [second])
    assert await account_ib_floor(session, s.company_id, "1930", date(2026, 12, 31)) == AccountIbFloor(Y2026, Decimal("500.00"), [first])
    assert await account_ib_floor(session, s.company_id, "1930", Y2027) == AccountIbFloor(Y2027, Decimal("-750.25"), [second])
    assert await account_ib_floor(session, s.company_id, "1930", date(2025, 12, 31)) is None

  async def test_sums_every_ib_verifikat_of_the_day(self, session: AsyncSession) -> None:
    s = await _company(session)
    a = await _ib(session, s, 1, Y2026, "300")
    b = await _ib(session, s, 2, Y2026, "200")
    floor = await account_ib_floor(session, s.company_id, "1930")
    assert floor is not None
    assert (floor.floor_date, floor.amount, sorted(floor.entry_ids, key=str)) == (Y2026, Decimal("500.00"), sorted([a, b], key=str))

  async def test_skips_a_day_whose_ib_verifikat_cancel_on_the_account(self, session: AsyncSession) -> None:
    s = await _company(session)
    first = await _ib(session, s, 1, Y2026, "400")
    await _ib(session, s, 1, Y2027, "250")
    await _ib(session, s, 2, Y2027, "-250")
    assert await account_ib_floor(session, s.company_id, "1930") == AccountIbFloor(Y2026, Decimal("400.00"), [first])

  async def test_keeps_a_single_ib_of_zero(self, session: AsyncSession) -> None:
    s = await _company(session)
    await _ib(session, s, 1, Y2026, "400")
    zero = await insert_posted_journal_entry(
      session,
      s,
      voucher_number=1,
      entry_date=Y2027,
      fiscal_period_id=_period(s, Y2027),
      source_type="opening_balance",
      voucher_series="IB",
      lines=(Line("1930", debit_amount=100), Line("1930", credit_amount=100), Line("1910", debit_amount=5), Line("2099", credit_amount=5)),
    )
    assert await account_ib_floor(session, s.company_id, "1930") == AccountIbFloor(Y2027, Decimal("0.00"), [zero])

  async def test_ignores_an_ib_label_off_a_fiscal_years_first_day(self, session: AsyncSession) -> None:
    s = await _company(session)
    first = await _ib(session, s, 1, Y2026, "400")
    await _ib(session, s, 2, date(2026, 6, 15), "999")
    assert await account_ib_floor(session, s.company_id, "1930") == AccountIbFloor(Y2026, Decimal("400.00"), [first])

  async def test_ignores_drafts_and_other_source_types(self, session: AsyncSession) -> None:
    s = await _company(session)
    first = await _ib(session, s, 1, Y2026, "400")
    await _ib(session, s, 0, Y2027, "700", status="draft")
    await insert_posted_journal_entry(
      session, s, voucher_number=1, entry_date=Y2027, fiscal_period_id=_period(s, Y2027), lines=(Line("1930", debit_amount=50), Line("3001", credit_amount=50))
    )
    assert await account_ib_floor(session, s.company_id, "1930") == AccountIbFloor(Y2026, Decimal("400.00"), [first])

  async def test_reads_only_the_named_company(self, session: AsyncSession) -> None:
    s = await _company(session)
    other = await _company(session)
    await _ib(session, other, 1, Y2026, "400")
    assert await account_ib_floor(session, s.company_id, "1930") is None

  async def test_shows_a_signed_in_caller_only_their_own_companies(self, session: AsyncSession) -> None:
    s = await _company(session)
    entry = await _ib(session, s, 1, Y2026, "400")
    stranger = await insert_user(session)
    async with as_user(session, s.user_id, s.company_id):
      assert await account_ib_floor(session, s.company_id, "1930") == AccountIbFloor(Y2026, Decimal("400.00"), [entry])
    async with as_user(session, stranger):
      assert await account_ib_floor(session, s.company_id, "1930") is None
