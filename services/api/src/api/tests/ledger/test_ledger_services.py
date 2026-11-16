"""Database round trips of ledger services the ported route tests do not reach (their own Accounted tests are rows of
later chunks: riksbanken.test.ts in ledger.api.08, the account-* lib tests in bookkeeping.api.02). Not case ports:
they guard the SQL the services run, which swallow or skip errors by design and would otherwise fail silently."""

from decimal import Decimal
from uuid import UUID

import pytest
from api.accounts.account_backfill import backfill_standard_bas_accounts
from api.accounts.account_validation import find_missing_active_accounts, find_unresolvable_accounts
from api.currency import riksbanken
from api.models.user import User
from api.tests.ledger.conftest import account_row, insert_account
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class TestExchangeRateCache:
  async def test_a_written_rate_is_read_back_and_the_first_writer_wins(self, session: AsyncSession) -> None:
    await riksbanken._write_cached_rate(session, "EUR", "2025-01-15", {"currency": "EUR", "rate": Decimal("11.42"), "date": "2025-01-15"})
    await riksbanken._write_cached_rate(session, "EUR", "2025-01-15", {"currency": "EUR", "rate": Decimal("99"), "date": "2025-01-15"})
    assert await riksbanken.read_cached_rate(session, "EUR", "2025-01-15") == {"currency": "EUR", "rate": Decimal("11.42"), "date": "2025-01-15"}
    assert await riksbanken.read_cached_rate(session, "EUR", "2025-01-16") is None
    # The degraded-mode fallback: the latest cached observation on or before the day.
    assert (await riksbanken._read_latest_cached_rate(session, "EUR", "2025-01-20")) == {"currency": "EUR", "rate": Decimal("11.42"), "date": "2025-01-15"}


class TestBackfillAndValidation:
  async def test_backfill_seeds_a_missing_bas_account_and_never_resurrects_an_inactive_one(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_account(session, company, user.id, "6580", is_active=False)
    seeded = await backfill_standard_bas_accounts(session, company, user.id, ["3740", "6580", "0000"])
    assert seeded == ["3740"]
    row = await account_row(session, company, "3740")
    assert (row["account_name"], row["plan_type"], row["is_active"], row["sru_code"]) == ("Öres- och kronutjämning", "full_bas", True, "7410")
    assert (await account_row(session, company, "6580"))["is_active"] is False

  async def test_find_unresolvable_accounts_reports_unknown_and_deactivated_numbers_only(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_account(session, company, user.id, "1930")
    await insert_account(session, company, user.id, "6580", is_active=False)
    numbers = ["1930", "3740", "6580", "0000", "1930", ""]
    assert await find_missing_active_accounts(session, company, numbers) == ["3740", "6580", "0000"]
    # 3740 is in BAS and absent: the engine seeds it, so it is resolvable.
    assert await find_unresolvable_accounts(session, company, numbers) == ["6580", "0000"]
