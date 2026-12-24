"""Port of src/lib/cash-accounts/__tests__/resolve-default-cash-account.test.ts (2). The TS checked the query's
filters; here rows outside them must not be picked."""

from uuid import UUID

import pytest
from api.cash_accounts.service import resolve_default_cash_account
from api.models.user import User
from api.tests.banking.conftest import insert_bank_connection, insert_cash_account
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class TestResolveDefaultCashAccount:
  async def test_asks_for_bank_accounts_only_so_a_company_card_never_takes_an_unassigned_row(self, session: AsyncSession, company: UUID) -> None:
    await insert_cash_account(session, company, ledger_account="2890", kind="card")
    await insert_cash_account(session, company, ledger_account="1950", enabled=False)
    await insert_cash_account(session, company, ledger_account="1960", currency="EUR")
    bank = await insert_cash_account(session, company, ledger_account="1940")
    assert await resolve_default_cash_account(session, company, "sek") == {"id": str(bank), "ledger_account": "1940"}

  async def test_answers_none_when_the_read_fails_so_the_row_stays_unassigned(self, session: AsyncSession, company: UUID) -> None:
    await insert_cash_account(session, company)
    await session.execute(text("ALTER TABLE cash_accounts RENAME COLUMN kind TO kind_gone"))
    assert await resolve_default_cash_account(session, company, "SEK") is None

  async def test_narrows_to_the_bank_connection_a_caller_names(self, session: AsyncSession, company: UUID, user: User) -> None:
    # No TS case: the optional bankConnectionId argument.
    connection = await insert_bank_connection(session, company, user.id)
    await insert_cash_account(session, company, is_primary=True)
    own = await insert_cash_account(session, company, ledger_account="1940", bank_connection_id=connection)
    assert await resolve_default_cash_account(session, company, "SEK", connection) == {"id": str(own), "ledger_account": "1940"}
