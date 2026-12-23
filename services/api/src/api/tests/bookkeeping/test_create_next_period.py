"""The createNextPeriod cases of src/lib/core/bookkeeping/__tests__/period-service.test.ts ("createNextPeriod" and
"createNextPeriod chain healing"), against the database. The file's other cases belong to the rest of the period
service (bookkeeping.api.09/.10)."""

from datetime import date
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.period_service import PeriodServiceError, create_next_period, fiscal_year_in_the_way, insert_fiscal_year_after
from api.tests.fixtures.pg import Seeded, insert_company, insert_company_member, insert_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def period(session: AsyncSession, s: Seeded | tuple[UUID, UUID], start: str, end: str, previous: UUID | None = None) -> UUID:
  user_id, company_id = (s.user_id, s.company_id) if isinstance(s, Seeded) else s
  period_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO fiscal_periods (id, user_id, company_id, name, period_start, period_end, previous_period_id)
      VALUES (:id, :u, :c, :n, :s, :e, :prev)
    """),
    {"id": period_id, "u": user_id, "c": company_id, "n": f"P {start}", "s": date.fromisoformat(start), "e": date.fromisoformat(end), "prev": previous},
  )
  return period_id


async def company(session: AsyncSession, start: str, end: str) -> Seeded:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  await insert_company_member(session, company_id, user_id, "owner")
  return Seeded(user_id, company_id, await period(session, (user_id, company_id), start, end))


class TestCreateNextPeriod:
  async def test_calculates_correct_dates_for_standard_jan_dec_fiscal_year(self, session: AsyncSession) -> None:
    s = await company(session, "2024-01-01", "2024-12-31")
    result = await create_next_period(session, s.company_id, s.user_id, s.fiscal_period_id)
    assert (result["period_start"], result["period_end"], result["name"]) == ("2025-01-01", "2025-12-31", "Räkenskapsår 2025")
    assert result["previous_period_id"] == str(s.fiscal_period_id)

  async def test_calculates_correct_dates_for_broken_jul_jun_fiscal_year(self, session: AsyncSession) -> None:
    s = await company(session, "2023-07-01", "2024-06-30")
    result = await create_next_period(session, s.company_id, s.user_id, s.fiscal_period_id)
    assert (result["period_start"], result["period_end"], result["name"]) == ("2024-07-01", "2025-06-30", "Räkenskapsår 2024/2025")

  async def test_refuses_when_the_next_period_overlaps_an_existing_one(self, session: AsyncSession) -> None:
    s = await company(session, "2024-01-01", "2024-12-31")
    await period(session, s, "2025-06-01", "2025-12-31")
    with pytest.raises(PeriodServiceError, match="^Next fiscal period already exists or overlaps with an existing period$"):
      await create_next_period(session, s.company_id, s.user_id, s.fiscal_period_id)

  async def test_refuses_a_missing_current_period(self, session: AsyncSession) -> None:
    s = await company(session, "2024-01-01", "2024-12-31")
    with pytest.raises(PeriodServiceError, match="^Current fiscal period not found$") as refused:
      await create_next_period(session, s.company_id, s.user_id, uuid4())
    assert getattr(refused.value, "code", None) == "PERIOD_NOT_FOUND"


class TestInsertFiscalYearAfter:
  """The half of createNextPeriod other doors create a year through (f55bc8614; no TS case of its own)."""

  async def test_inserts_a_companys_only_year_without_a_predecessor(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id)
    await insert_company_member(session, company_id, user_id, "owner")
    created = await insert_fiscal_year_after(session, company_id, user_id, None, {"start": "2025-01-01", "end": "2025-12-31"})
    assert (created["name"], created["previous_period_id"]) == ("Räkenskapsår 2025", None)

  async def test_names_the_earliest_year_in_the_way(self, session: AsyncSession) -> None:
    s = await company(session, "2024-01-01", "2024-12-31")
    await period(session, s, "2025-01-01", "2025-12-31", previous=s.fiscal_period_id)
    assert await fiscal_year_in_the_way(session, s.company_id, {"start": "2024-07-01", "end": "2025-06-30"}) == "2024-01-01"
    assert await fiscal_year_in_the_way(session, s.company_id, {"start": "2026-01-01", "end": "2026-12-31"}) is None


class TestCreateNextPeriodChainHealing:
  async def test_relinks_a_successor_that_was_chained_across_the_gap_onto_the_new_period(self, session: AsyncSession) -> None:
    s = await company(session, "2024-05-01", "2025-04-30")
    successor = await period(session, s, "2026-05-01", "2027-04-30", previous=s.fiscal_period_id)
    created = await create_next_period(session, s.company_id, s.user_id, s.fiscal_period_id)
    assert (created["period_start"], created["period_end"]) == ("2025-05-01", "2026-04-30")
    relinked = (await session.execute(text("SELECT previous_period_id FROM fiscal_periods WHERE id = :id"), {"id": successor})).scalar_one()
    assert str(relinked) == created["id"]

  async def test_asks_for_the_year_starting_the_day_after_whatever_it_was_linked_to(self, session: AsyncSession) -> None:
    s = await company(session, "2025-01-01", "2025-12-31")
    unlinked = await period(session, s, "2027-01-01", "2027-12-31")
    later = await period(session, s, "2028-01-01", "2028-12-31", previous=unlinked)
    created = await create_next_period(session, s.company_id, s.user_id, s.fiscal_period_id)
    links = {r[0]: r[1] for r in await session.execute(text("SELECT id, previous_period_id FROM fiscal_periods WHERE company_id = :c"), {"c": s.company_id})}
    assert str(links[unlinked]) == created["id"]
    assert links[later] == unlinked
