"""Port of tests/pg/vacation-year-basis-default.pg.test.ts (20261124191700_new_companies_statutory_vacation_year, 3
cases): a new company's settings row starts on the semesterlagen's semesterår, 1 April to 31 March (3 §), and every row
stored before the migration keeps its basis. The migration is one statement of the baseline file
0006_platform_schema_01.sql; the replay case runs that statement."""

import re
from pathlib import Path

import pytest
from api.tests.fixtures.pg import Seeded, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SCHEMA_SQL = Path(__file__).resolve().parents[4] / "migrations" / "baseline" / "0006_platform_schema_01.sql"


def _migration_statement() -> str:
  statements = re.findall(r"^ALTER TABLE public\.company_settings ALTER COLUMN salary_vacation_year_basis .*;$", SCHEMA_SQL.read_text(), re.M)
  assert len(statements) == 1
  return statements[0]


async def _insert_settings(session: AsyncSession, seeded: Seeded) -> None:
  await session.execute(text("INSERT INTO company_settings (company_id, user_id) VALUES (:c, :u)"), {"c": seeded.company_id, "u": seeded.user_id})


async def _basis(session: AsyncSession, seeded: Seeded) -> str | None:
  return await scalar(session, "SELECT salary_vacation_year_basis FROM company_settings WHERE company_id = :c", c=seeded.company_id)


class TestVacationYearBasisDefault:
  async def test_gives_a_new_settings_row_the_statutory_year_1_april_to_31_march(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await _insert_settings(session, seeded)
    assert await _basis(session, seeded) == "statutory_apr_mar"

  async def test_leaves_a_row_stored_before_the_migration_on_the_calendar_year_and_only_a_later_row_starts_statutory(self, session: AsyncSession) -> None:
    existing = await seed_company(session)
    created = await seed_company(session)
    # The column as it stood before the migration, and a company saved then.
    await session.execute(text("ALTER TABLE company_settings ALTER COLUMN salary_vacation_year_basis SET DEFAULT 'calendar'"))
    await _insert_settings(session, existing)
    assert await _basis(session, existing) == "calendar"

    await session.execute(text(_migration_statement()))

    assert await _basis(session, existing) == "calendar"
    await _insert_settings(session, created)
    assert await _basis(session, created) == "statutory_apr_mar"

  async def test_still_stores_the_calendar_year_when_a_company_saves_it(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await session.execute(
      text("INSERT INTO company_settings (company_id, user_id, salary_vacation_year_basis) VALUES (:c, :u, 'calendar')"),
      {"c": seeded.company_id, "u": seeded.user_id},
    )
    assert await _basis(session, seeded) == "calendar"
