"""Port of src/lib/reports/ink2/__tests__/prior-year-deficit.test.ts (4 cases): the INK2S 4.14 a reminder. The previous year is
a fiscal_periods row; the engine's declaration of it is the test's."""

from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from api.tax.ink2.prior_year_deficit import PriorYearDeficit, prior_year_deficit, prior_year_deficit_warning
from api.tests.tax.conftest import Database
from api.tests.tax.ink2_trial_balance import money
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CURRENT = {"period_start": "2025-01-01", "previous_period_id": None}


def declaration(underskott: float) -> AsyncMock:
  return AsyncMock(return_value={"ink2s": {"7770": money(underskott)}})


class TestPriorYearDeficit:
  async def read(self, session: AsyncSession, company: UUID, declaration_of: Any) -> PriorYearDeficit | None:
    return await prior_year_deficit(session, company, CURRENT, declaration_of)

  async def test_gives_last_years_4_16_underskott_whole_kronor_with_the_years_name(self, session: AsyncSession, db: Database, company: UUID) -> None:
    previous = await db.fiscal_period(company, "2024-01-01", "2024-12-31", "Räkenskapsår 2024")
    declaration_of = declaration(84_210.9)

    hint = await self.read(session, company, declaration_of)

    assert hint == PriorYearDeficit("Räkenskapsår 2024", 84_210)
    declaration_of.assert_awaited_once_with(previous)
    warning = prior_year_deficit_warning(hint)
    assert "underskott på 84210 kr" in warning
    assert "punkt 4.14a" in warning

  async def test_is_quiet_when_last_year_ended_in_an_overskott(self, session: AsyncSession, db: Database, company: UUID) -> None:
    await db.fiscal_period(company, "2024-01-01", "2024-12-31")
    declaration_of = declaration(0)
    assert await self.read(session, company, declaration_of) is None
    declaration_of.assert_awaited_once()

  async def test_is_quiet_without_a_previous_year_next_to_this_one(self, session: AsyncSession, db: Database, company: UUID) -> None:
    await db.fiscal_period(company, "2023-01-01", "2023-12-31")
    declaration_of = declaration(84_210)
    assert await self.read(session, company, declaration_of) is None
    declaration_of.assert_not_awaited()

  async def test_never_fails_the_declaration_when_last_year_cannot_be_read(self, session: AsyncSession, db: Database, company: UUID) -> None:
    await db.fiscal_period(company, "2024-01-01", "2024-12-31")
    declaration_of = AsyncMock(side_effect=RuntimeError("no books"))
    assert await self.read(session, company, declaration_of) is None
    declaration_of.assert_awaited_once()
