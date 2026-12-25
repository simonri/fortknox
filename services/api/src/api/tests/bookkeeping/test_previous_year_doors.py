"""Port of src/lib/core/bookkeeping/__tests__/previous-year-doors.test.ts (8 cases) on real rows.

The year before a räkenskapsår ends the day before it starts; a year across a gap is never it
(api.bookkeeping.period_service.resolve_previous_fiscal_period). Each door here answered "the nearest earlier year" or
read the year itself: 2024 is missing, 92 years in production sit behind such a gap.

The doors belong to closing, import_export and reports; a case is needs_stub while its owner has not ported the door, which
calls resolve_previous_fiscal_period.
"""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping.fiscal_year_service import OperationContext
from api.closing import service as closing
from api.common.logger import create_logger
from api.reports import service as reports
from api.settings import settings
from api.sie import service as sie
from api.tax.ink2 import engine as ink2_engine
from api.tests.bookkeeping.test_period_service import journal_entry, period
from api.tests.fixtures.accounted_opening_sql import use_accounted_opening_sql
from api.tests.fixtures.pg import Seeded, insert_company, insert_company_member, insert_fiscal_period, insert_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def aktiebolag(session: AsyncSession, first_year: int) -> Seeded:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, entity_type="aktiebolag")
  await insert_company_member(session, company_id, user_id, "owner")
  await session.execute(text("INSERT INTO company_settings (company_id, user_id, entity_type) VALUES (:c, :u, 'aktiebolag')"), {"c": company_id, "u": user_id})
  first = await insert_fiscal_period(
    session, user_id, company_id, name=f"fy{first_year}", period_start=date(first_year, 1, 1), period_end=date(first_year, 12, 31)
  )
  return Seeded(user_id, company_id, first)


async def next_year(session: AsyncSession, s: Seeded, year: int, *, linked: bool = False) -> UUID:
  """A later year, linked to the company's first one only when `linked`."""
  columns = {"previous_period_id": s.fiscal_period_id} if linked else {}
  return await period(session, s, f"{year}-01-01", f"{year}-12-31", **columns)


@pytest.mark.needs_stub("api.closing.service.propose_loss_carryforward")
class TestLossCarryforwardProposal:
  async def propose(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, s: Seeded, period_id: UUID) -> Any:
    """2023 carried 90 000 forward, in the register, on its INK2 and on a slutskattebesked."""
    monkeypatch.setattr(settings, "BOLAGET_COMPANY_IDS", "*")
    ids = {"c": s.company_id, "p": s.fiscal_period_id}
    await session.execute(
      text("INSERT INTO tax_loss_carryforwards (company_id, fiscal_period_id, carried_forward, updated_by) VALUES (:c, :p, 90000, :u)"), {**ids, "u": s.user_id}
    )
    await session.execute(
      text("""
        INSERT INTO tax_assessment_notices (company_id, fiscal_period_id, decision_type, decision_date, payment_due_date)
        VALUES (:c, :p, 'final', DATE '2024-11-29', DATE '2025-02-12')
      """),
      ids,
    )

    async def ink2(_session: Any, _company_id: Any, fiscal_period_id: Any) -> dict[str, Any]:
      deficit = 90_000 if str(fiscal_period_id) == str(s.fiscal_period_id) else 0
      return {"ink2s": {"7670": 0, "7770": deficit, "7763": 0}}

    monkeypatch.setattr(ink2_engine, "generate_ink2_declaration", ink2)
    ctx = OperationContext(session=session, company_id=s.company_id, user_id=s.user_id, log=create_logger("test"))
    outcome = await closing.propose_loss_carryforward(ctx, str(period_id))
    assert outcome.ok is True
    return outcome.data

  async def test_offers_no_deficit_from_two_years_back_as_last_years(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await aktiebolag(session, 2023)
    data = await self.propose(session, monkeypatch, s, await next_year(session, s, 2025, linked=True))
    assert (data["previous_fiscal_period"], data["candidates"]) == (None, [])

  async def test_offers_the_year_that_ends_the_day_before(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await aktiebolag(session, 2023)
    data = await self.propose(session, monkeypatch, s, await next_year(session, s, 2024))
    assert data["previous_fiscal_period"]["id"] == str(s.fiscal_period_id)


@pytest.mark.needs_stub("api.sie.service.previous_year_has_bookkeeping")
class TestSieOpeningBalanceReview:
  async def test_takes_no_evidence_from_a_year_across_a_gap(self, session: AsyncSession) -> None:
    s = await aktiebolag(session, 2023)
    await journal_entry(session, s, entry_date="2023-06-01")
    await next_year(session, s, 2025, linked=True)
    assert await sie.previous_year_has_bookkeeping(session, s.company_id, "2025-01-01") is False

  async def test_reads_the_year_that_ends_the_day_before(self, session: AsyncSession) -> None:
    s = await aktiebolag(session, 2023)
    await journal_entry(session, s, entry_date="2023-06-01")
    await next_year(session, s, 2024)
    assert await sie.previous_year_has_bookkeeping(session, s.company_id, "2024-01-01") is True


@pytest.mark.needs_stub("api.sie.service.ensure_sie_fiscal_period")
class TestSieImportChainLink:
  async def inserted_link(self, session: AsyncSession, s: Seeded) -> UUID | None:
    created = await sie.ensure_sie_fiscal_period(session, s.company_id, s.user_id, "2025-01-01", "2025-12-31")
    return (await session.execute(text("SELECT previous_period_id FROM fiscal_periods WHERE id = CAST(:p AS uuid)"), {"p": created})).scalar_one()

  async def test_links_a_new_year_to_the_one_ending_the_day_before(self, session: AsyncSession) -> None:
    s = await aktiebolag(session, 2024)
    assert await self.inserted_link(session, s) == s.fiscal_period_id

  async def test_leaves_a_year_across_a_gap_unlinked(self, session: AsyncSession) -> None:
    s = await aktiebolag(session, 2023)
    assert await self.inserted_link(session, s) is None


class TestKassaflodesanalysComparisonColumn:
  @pytest.fixture(autouse=True)
  def opening_sql(self, monkeypatch: pytest.MonkeyPatch) -> None:
    use_accounted_opening_sql(monkeypatch)

  async def status_of(self, session: AsyncSession, s: Seeded, current: UUID) -> str:
    report = await reports.generate_kassaflodesanalys_with_statement(session, s.company_id, str(current), include_previous_year=True)
    return report["statement"]["previous_status"]

  async def test_finds_no_comparison_year_across_a_gap(self, session: AsyncSession) -> None:
    s = await aktiebolag(session, 2023)
    assert await self.status_of(session, s, await next_year(session, s, 2025, linked=True)) == "no_previous_period"

  async def test_reads_the_adjacent_year(self, session: AsyncSession) -> None:
    s = await aktiebolag(session, 2024)
    assert await self.status_of(session, s, await next_year(session, s, 2025, linked=True)) == "no_activity"
