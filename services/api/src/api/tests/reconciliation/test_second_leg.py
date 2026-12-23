"""src/lib/reconciliation/second-leg.ts has no test of its own in Accounted: a transfer between own accounts, judged on
each of them."""

from datetime import date

import pytest
from api.reconciliation.second_leg import read_second_legs
from api.tests.fixtures.pg import Seeded
from api.tests.reconciliation.rows import L, bank_lines, cash_account, entry, transaction
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

JUNE_10 = date(2026, 6, 10)


class TestReadSecondLegs:
  async def test_names_the_verifikat_another_accounts_row_holds_and_only_on_the_account_no_row_books(self, session: AsyncSession, tenant: Seeded) -> None:
    await cash_account(session, tenant.company_id, "1930", is_primary=True)
    savings = await cash_account(session, tenant.company_id, "1940")
    transfer = await entry(session, tenant, 1, [L("1930", 1500), L("1940", 0, 1500)], on=JUNE_10)
    await transaction(session, tenant, -1500, JUNE_10, journal_entry_id=transfer, cash_account_id=savings)
    unheld = await entry(session, tenant, 2, bank_lines(300), on=JUNE_10)

    assert await read_second_legs(session, tenant.company_id, "1930", [str(transfer), str(unheld)]) == {str(transfer)}
    assert await read_second_legs(session, tenant.company_id, "1940", [transfer]) == set()
    # Only the verifikat asked about are answered for.
    assert await read_second_legs(session, tenant.company_id, "1930", [unheld]) == set()
    assert await read_second_legs(session, tenant.company_id, "1930", []) == set()

  async def test_is_no_second_leg_once_the_accounts_own_row_holds_it_too(self, session: AsyncSession, tenant: Seeded) -> None:
    checking = await cash_account(session, tenant.company_id, "1930", is_primary=True)
    savings = await cash_account(session, tenant.company_id, "1940")
    transfer = await entry(session, tenant, 1, [L("1930", 1500), L("1940", 0, 1500)], on=JUNE_10)
    for amount, account in ((-1500, savings), (1500, checking)):
      await transaction(session, tenant, amount, JUNE_10, journal_entry_id=transfer, cash_account_id=account)
    assert await read_second_legs(session, tenant.company_id, "1930", [transfer]) == set()
