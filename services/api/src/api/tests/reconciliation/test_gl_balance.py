"""src/lib/reconciliation/__tests__/gl-balance.test.ts against api.reconciliation.gl_balance, on real verifikat.

The TS asserted the PostgREST filters it built (status in posted/reversed, lte/lt on entry_date, eq on the account);
here each filter is a row that it must keep or drop: a draft and another account's line beside the counted ones, an
entry on the exclusive bound, an IB past the cutoff. The read failures are real database errors."""

from datetime import date
from decimal import Decimal

import pytest
from api.reconciliation.gl_balance import LEDGER_BALANCE_STATUSES, OpeningBalanceFloor, find_opening_balance_floor, sum_account_balance
from api.tests.fixtures.pg import Seeded
from api.tests.port_manifest import behind_pin
from api.tests.reconciliation.rows import L, entry, failing_statements, fiscal_year, reverse
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def on_1630(amount: Decimal | int | str) -> tuple[L, L]:
  value = Decimal(str(amount))
  if value >= 0:
    return (L("1630", debit_amount=value), L("2710", credit_amount=value))
  return (L("1630", credit_amount=-value), L("2710", debit_amount=-value))


class TestSumAccountBalance:
  async def test_sums_debit_minus_credit_over_posted_and_reversed_entries(self, session: AsyncSession, tenant: Seeded) -> None:
    await entry(session, tenant, 1, on_1630(1000), on=date(2026, 3, 1))
    # Reversed before the cutoff, its storno after it: the reversed original still counts (the trial-balance rule).
    original = await entry(session, tenant, 2, on_1630("-250.5"), on=date(2026, 8, 1))
    await reverse(session, tenant, original, 3, on_1630("250.5"), on=date(2026, 9, 1))
    await entry(session, tenant, 0, on_1630(77), on=date(2026, 8, 2), status="draft")
    await entry(session, tenant, 4, (L("1930", debit_amount=40), L("3001", credit_amount=40)), on=date(2026, 8, 3))
    await entry(session, tenant, 5, on_1630(9), on=date(2026, 8, 21))

    total = await sum_account_balance(session, tenant.company_id, "1630", cutoff_date="2026-08-20")

    assert total == Decimal("749.5")
    assert LEDGER_BALANCE_STATUSES == ("posted", "reversed")
    # 2026-08-20 is inclusive: an entry on the cutoff counts.
    await entry(session, tenant, 6, on_1630(1), on=date(2026, 8, 20))
    assert await sum_account_balance(session, tenant.company_id, "1630", cutoff_date="2026-08-20") == Decimal("750.5")

  async def test_applies_before_date_as_an_exclusive_upper_bound(self, session: AsyncSession, tenant: Seeded) -> None:
    fp_2025 = await fiscal_year(session, tenant, 2025)
    await entry(session, tenant, 1, on_1630(10), on=date(2025, 1, 16), fiscal_period_id=fp_2025)
    await entry(session, tenant, 2, on_1630(500), on=date(2025, 1, 17), fiscal_period_id=fp_2025)

    assert await sum_account_balance(session, tenant.company_id, "1630", before_date="2025-01-17") == Decimal(10)

  async def test_returns_0_when_nothing_is_booked_on_the_account(self, session: AsyncSession, tenant: Seeded) -> None:
    assert await sum_account_balance(session, tenant.company_id, "1630") == 0

  async def test_returns_none_never_0_when_the_read_fails(self, session: AsyncSession, tenant: Seeded) -> None:
    async with failing_statements(session, "journal_entry_lines", "statement timeout", "57014"):
      assert await sum_account_balance(session, tenant.company_id, "1630") is None


class TestFindOpeningBalanceFloor:
  """The rule itself (a posted IB on a fiscal year's first day, a date whose IB entries cancel is none) is
  account_ib_floor, proved in tests/integrity/test_pg_account_ib_floor.py."""

  async def test_maps_the_row_the_database_answers(self, session: AsyncSession, tenant: Seeded) -> None:
    fp_2025 = await fiscal_year(session, tenant, 2025)
    fp_2027 = await fiscal_year(session, tenant, 2027)
    await entry(session, tenant, 1, on_1630(722), on=date(2025, 1, 1), source_type="opening_balance", fiscal_period_id=fp_2025)
    ib_2026 = await entry(session, tenant, 2, on_1630(-2768), on=date(2026, 1, 1), source_type="opening_balance")
    # Past the date asked for: p_through reaches the read.
    await entry(session, tenant, 3, on_1630(5), on=date(2027, 1, 1), source_type="opening_balance", fiscal_period_id=fp_2027)

    floor = await find_opening_balance_floor(session, tenant.company_id, "1630", "2026-09-27")

    assert floor == OpeningBalanceFloor(date="2026-01-01", amount=Decimal(-2768), entry_ids=[str(ib_2026)])

  @behind_pin("files", "src/lib/reconciliation/gl-balance.ts", "find_opening_balance_floor reads the lines itself, not account_ib_floor")
  async def test_answers_what_account_ib_floor_answers_when_a_dates_ibs_cancel(self, session: AsyncSession, tenant: Seeded) -> None:
    # Only the head read does this: it is what tells the RPC (asserted by name in the TS) from the old line read.
    fp_2025 = await fiscal_year(session, tenant, 2025)
    ib_2025 = await entry(session, tenant, 1, on_1630(722), on=date(2025, 1, 1), source_type="opening_balance", fiscal_period_id=fp_2025)
    await entry(session, tenant, 2, on_1630(400), on=date(2026, 1, 1), source_type="opening_balance")
    await entry(session, tenant, 3, on_1630(-400), on=date(2026, 1, 1), source_type="opening_balance")

    floor = await find_opening_balance_floor(session, tenant.company_id, "1630", "2026-09-27")

    assert floor == OpeningBalanceFloor(date="2025-01-01", amount=Decimal(722), entry_ids=[str(ib_2025)])

  async def test_returns_none_when_the_database_answers_no_floor(self, session: AsyncSession, tenant: Seeded) -> None:
    # An ordinary payment an import labelled opening_balance.
    await entry(session, tenant, 1, on_1630(3026), on=date(2026, 5, 12), source_type="opening_balance")
    assert await find_opening_balance_floor(session, tenant.company_id, "1630", "2026-09-27") is None

  async def test_raises_on_a_read_failure_instead_of_guessing_the_floor(self, session: AsyncSession, tenant: Seeded) -> None:
    await entry(session, tenant, 1, on_1630(100), on=date(2026, 1, 1), source_type="opening_balance")
    with pytest.raises(Exception, match="statement timeout"):
      async with failing_statements(session, "fiscal_periods", "statement timeout", "57014"):
        await find_opening_balance_floor(session, tenant.company_id, "1630", "2026-09-27")
