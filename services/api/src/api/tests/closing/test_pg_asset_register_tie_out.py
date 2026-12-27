"""The anläggningsregister against the books (src/lib/bokslut/assets/__tests__/register-ledger-tie-out.test.ts), the register in
Postgres and the trial balance planted."""

from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from api.closing.asset_register_tie_out import AssetRegisterDifference, asset_register_differences
from api.reports import service as reports
from api.tests.assets.pg_assets import insert_asset
from api.tests.bookkeeping.journal_fixtures import Calls, replace
from api.tests.fixtures.pg import Seeded, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def books(monkeypatch: pytest.MonkeyPatch, **balances: str) -> Calls:
  """A trial balance with the debit balances, by account (_1220="100000")."""
  rows = [{"account_number": account[1:], "closing_debit": Decimal(balance), "closing_credit": Decimal(0)} for account, balance in balances.items()]
  return replace(monkeypatch, reports, "generate_trial_balance", returns={"rows": rows})


async def register(session: AsyncSession, seed: Seeded, cost: str = "100000", **values: Any) -> None:
  asset_id = await insert_asset(session, seed)
  row = {"account": "1220", "acquired": date(2026, 3, 1), "disposed": None} | values
  await session.execute(
    text("""
      UPDATE assets SET acquisition_cost = :cost, bas_asset_account = :account, acquisition_date = :acquired, disposed_at = CAST(:disposed AS date),
                        disposed_proceeds = CASE WHEN CAST(:disposed AS date) IS NOT NULL THEN 0 END
      WHERE id = :id
    """),
    {**row, "cost": Decimal(cost), "id": asset_id},
  )


async def differences(session: AsyncSession, seed: Seeded) -> list[AssetRegisterDifference]:
  return await asset_register_differences(session, seed.company_id, fiscal_period_id=str(seed.fiscal_period_id), period_end="2026-12-31")


async def test_an_empty_register_reads_no_trial_balance(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  trial_balance = books(monkeypatch, _1220="999")
  await register(session, await seed_company(session))
  assert await differences(session, await seed_company(session)) == []
  assert trial_balance.args == []


async def test_nothing_when_the_account_carries_the_registered_cost(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  trial_balance = books(monkeypatch, _1220="150000.50", _1930="999")
  seed = await seed_company(session)
  await register(session, seed)
  await register(session, seed, "50000.50")
  assert await differences(session, seed) == []
  assert trial_balance.args[0][1:] == (seed.company_id, str(seed.fiscal_period_id))
  assert trial_balance.kwargs == [{"closing_entry": "include"}]


async def test_a_registered_asset_the_account_does_not_carry(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  books(monkeypatch, _1930="999")
  seed = await seed_company(session)
  await register(session, seed)
  assert await differences(session, seed) == [("1220", Decimal(100_000), Decimal(0))]


async def test_per_account_and_in_account_order(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  books(monkeypatch, _1210="1", _1220="400000", _1250="20000")
  seed = await seed_company(session)
  for account in ("1250", "1220", "1210"):
    await register(session, seed, "20000", account=account)
  assert await differences(session, seed) == [("1210", Decimal(20_000), Decimal(1)), ("1220", Decimal(20_000), Decimal(400_000))]


async def test_leaves_out_what_came_after_the_year_and_what_was_gone_by_its_last_day(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  books(monkeypatch, _1220="105000")
  seed = await seed_company(session)
  await register(session, seed)
  await register(session, seed, "70000", acquired=date(2027, 1, 15))
  await register(session, seed, "30000", disposed=date(2026, 12, 31))
  await register(session, seed, "5000", disposed=date(2027, 2, 1))
  assert await differences(session, seed) == []


@pytest.mark.parametrize(("balance", "reported"), [("100000.40", 0), ("100001", 1)])
async def test_a_difference_under_one_krona_is_not_reported(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, balance: str, reported: int) -> None:
  books(monkeypatch, _1220=balance)
  seed = await seed_company(session)
  await register(session, seed)
  assert len(await differences(session, seed)) == reported
