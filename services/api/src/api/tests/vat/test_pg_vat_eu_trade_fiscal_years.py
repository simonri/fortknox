"""Port of tests/pg/vat-eu-trade-fiscal-years.pg.test.ts: vat_eu_trade_fiscal_years (migration 20261114101159), whether each
helårsmoms period's books show EU trade as the nightly deadline job last read them. One row per period, keyed YYYY-MM.

- the member's read was RLS; it is the CompanyScoped hook (company_scope).
- the two writes run through tax's port of recordEuTradeChecks, whose statements the TS suite spelled out.
- "refuses every write by a member" asserted the authenticated role's 42501. Fortknox has no client database role (PLAN 4.1
  step 4); its counterpart is the scope: a stranger's UPDATE and DELETE reach no row.
"""

import pytest
import pytest_asyncio
from api.companies.scoping import company_scope
from api.models.vat import VatEuTradeFiscalYear
from api.tax.fiscal_year_eu_trade import record_eu_trade_checks
from api.tests.fixtures.pg import Seeded, refused, scalar, seed_company
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def seeded(session: AsyncSession) -> Seeded:
  return await seed_company(session)


async def insert_row(session: AsyncSession, seeded: Seeded, key: str, has_eu_trade: bool = True) -> None:
  await session.execute(
    text("INSERT INTO vat_eu_trade_fiscal_years (company_id, fiscal_year_end, has_eu_trade) VALUES (:c, :key, :eu)"),
    {"c": seeded.company_id, "key": key, "eu": has_eu_trade},
  )


async def answer(session: AsyncSession, seeded: Seeded, key: str) -> bool | None:
  return await scalar(
    session, "SELECT has_eu_trade FROM vat_eu_trade_fiscal_years WHERE company_id = :c AND fiscal_year_end = :key", c=seeded.company_id, key=key
  )


class TestVatEuTradeFiscalYears:
  async def test_lets_a_member_read_the_companys_periods_and_a_stranger_none(self, session: AsyncSession, seeded: Seeded) -> None:
    stranger = await seed_company(session)
    await insert_row(session, seeded, "2026-12")
    own = select(VatEuTradeFiscalYear.fiscal_year_end, VatEuTradeFiscalYear.has_eu_trade, VatEuTradeFiscalYear.checked_at.is_not(None)).where(
      VatEuTradeFiscalYear.company_id == seeded.company_id
    )

    async with company_scope(session, seeded.user_id, seeded.company_id):
      assert [tuple(row) for row in await session.execute(own)] == [("2026-12", True, True)]
    for company_id in (stranger.company_id, seeded.company_id):
      async with company_scope(session, stranger.user_id, company_id):
        assert (await session.execute(own)).all() == []

  async def test_a_strangers_writes_reach_no_row(self, session: AsyncSession, seeded: Seeded) -> None:
    stranger = await seed_company(session)
    await insert_row(session, seeded, "2025-12", False)
    async with company_scope(session, stranger.user_id, stranger.company_id):
      await session.execute(
        update(VatEuTradeFiscalYear).where(VatEuTradeFiscalYear.company_id == seeded.company_id).values(has_eu_trade=True),
        execution_options={"synchronize_session": False},
      )
      await session.execute(
        delete(VatEuTradeFiscalYear).where(VatEuTradeFiscalYear.company_id == seeded.company_id), execution_options={"synchronize_session": False}
      )
    assert await answer(session, seeded, "2025-12") is False

  async def test_turns_a_no_into_a_yes_and_never_a_yes_into_a_no(self, session: AsyncSession, seeded: Seeded) -> None:
    for read, recorded in ((False, False), (True, True), (False, True)):
      await record_eu_trade_checks(session, seeded.company_id, {"2026-12": read})
      assert await answer(session, seeded, "2026-12") is recorded

  async def test_keeps_one_row_per_period_requires_the_answer_and_refuses_a_key_that_is_not_a_month(self, session: AsyncSession, seeded: Seeded) -> None:
    await insert_row(session, seeded, "2026-06")
    async with refused(session, "duplicate key"):
      await insert_row(session, seeded, "2026-06")
    async with refused(session, "null value"):
      await session.execute(text("INSERT INTO vat_eu_trade_fiscal_years (company_id, fiscal_year_end) VALUES (:c, '2026-07')"), {"c": seeded.company_id})
    async with refused(session, "check constraint"):
      await insert_row(session, seeded, "2026-13")
