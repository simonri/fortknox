"""Port of tests/pg/salary-run-booked-marks-employer.pg.test.ts (20260904191000_salary_run_booked_marks_employer,
5 cases): booking a salary run is evidence that the company pays salaries. The salary_runs_booked_marks_employer
trigger (mark_company_pays_salaries_on_booked_run, kept SQL) flips company_settings.pays_salaries and fills a
never-attested employer_registered, but never overrides an explicit employer answer. All cases run.

The no-op case compared updated_at before and after. Here the test is one transaction, where now() never moves, so the
settings row is seeded with an updated_at in the past: a write by the trigger would move it to now().
"""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import insert_company, insert_user, scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PAST = datetime(2026, 1, 1, tzinfo=UTC)


async def _seed(session: AsyncSession, *, pays_salaries: bool = False, employer_registered: bool | None = None) -> tuple[UUID, UUID]:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  await session.execute(
    text("""
      INSERT INTO company_settings (user_id, company_id, pays_salaries, employer_registered, updated_at)
      VALUES (:u, :c, :pays, :employer, :past)
    """),
    {"u": user_id, "c": company_id, "pays": pays_salaries, "employer": employer_registered, "past": PAST},
  )
  return user_id, company_id


async def _insert_run(session: AsyncSession, company_id: UUID, user_id: UUID, status: str, month: int = 6) -> UUID:
  run_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO salary_runs (id, company_id, user_id, period_year, period_month, payment_date, status)
      VALUES (:id, :c, :u, 2026, :m, '2026-06-25', :s)
    """),
    {"id": run_id, "c": company_id, "u": user_id, "m": month, "s": status},
  )
  return run_id


async def _flags(session: AsyncSession, company_id: UUID) -> dict[str, Any]:
  row = await session.execute(text("SELECT pays_salaries, employer_registered FROM company_settings WHERE company_id = :c"), {"c": company_id})
  return dict(row.mappings().one())


class TestSalaryRunsBookedMarksEmployerTrigger:
  async def test_leaves_the_flags_at_their_defaults_while_the_run_is_a_draft(self, session: AsyncSession) -> None:
    user_id, company_id = await _seed(session)
    await _insert_run(session, company_id, user_id, "draft")
    assert await _flags(session, company_id) == {"pays_salaries": False, "employer_registered": None}

  async def test_marks_the_company_as_paying_salaries_when_a_run_is_booked(self, session: AsyncSession) -> None:
    user_id, company_id = await _seed(session)
    run_id = await _insert_run(session, company_id, user_id, "draft")
    await session.execute(text("UPDATE salary_runs SET status = 'booked' WHERE id = :id"), {"id": run_id})
    assert await _flags(session, company_id) == {"pays_salaries": True, "employer_registered": True}

  async def test_also_fires_for_a_run_inserted_directly_as_booked(self, session: AsyncSession) -> None:
    user_id, company_id = await _seed(session)
    await _insert_run(session, company_id, user_id, "booked")
    assert await _flags(session, company_id) == {"pays_salaries": True, "employer_registered": True}

  async def test_never_overrides_an_explicitly_attested_employer_registered_false(self, session: AsyncSession) -> None:
    user_id, company_id = await _seed(session, employer_registered=False)
    await _insert_run(session, company_id, user_id, "booked")
    assert await _flags(session, company_id) == {"pays_salaries": True, "employer_registered": False}

  async def test_is_a_no_op_for_a_company_whose_flags_are_already_set(self, session: AsyncSession) -> None:
    user_id, company_id = await _seed(session, pays_salaries=True, employer_registered=True)
    updated_at = "SELECT updated_at FROM company_settings WHERE company_id = :c"
    before = await scalar(session, updated_at, c=company_id)
    assert before == PAST
    await _insert_run(session, company_id, user_id, "booked")
    assert await scalar(session, updated_at, c=company_id) == before
