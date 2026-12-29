"""The years a top-up of files from one program can add vouchers to (port of
src/lib/import/__tests__/sie-append-years.test.ts, 5 cases)."""

from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.sie import append
from api.sie.append import SIEAppendYear, appendable_sie_years
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_fiscal_period, insert_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class Company:
  def __init__(self, session: AsyncSession, user_id: UUID, company_id: UUID) -> None:
    self.session, self.user_id, self.id = session, user_id, company_id

  async def year(self, year: int, assignment: str | None = None) -> UUID:
    period = await insert_fiscal_period(
      self.session, self.user_id, self.id, period_start=date(year, 1, 1), period_end=date(year, 12, 31), name=str(year), is_closed=False
    )
    if assignment:
      await self.session.execute(text(f"UPDATE fiscal_periods SET {assignment} WHERE id = :p"), {"p": period})
    return period

  async def base(self, period: UUID, program: str | None, source_year: str = "null", *, day: int = 1, **values: Any) -> str:
    row = {"id": uuid4(), "job_state": "completed", "job_kind": "import", "base_import_id": None, **values}
    await self.session.execute(
      text("""INSERT INTO sie_imports (id, company_id, user_id, filename, file_hash, sie_type, status, job_phase, job_state, job_kind, base_import_id,
                fiscal_period_id, created_at, migration_documentation)
              VALUES (:id, :c, :u, 'year.se', gen_random_uuid()::text, 4, 'completed', 'finalize', :job_state, :job_kind, :base_import_id,
                :p, :at, jsonb_build_object('sourceSystem', CAST(:program AS text), 'fiscalYear', CAST(:year AS jsonb)))"""),
      {**row, "c": self.id, "u": self.user_id, "p": period, "at": datetime(2026, 9, day, tzinfo=UTC), "program": program, "year": source_year},
    )
    return str(row["id"])

  async def years(self) -> list[SIEAppendYear]:
    return await appendable_sie_years(self.session, self.id, "Fortnox")


@pytest_asyncio.fixture
async def company(session: AsyncSession) -> Company:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  await insert_company_member(session, company_id, user_id, "owner")
  return Company(session, user_id, company_id)


async def test_names_each_open_year_from_the_program_oldest_first(company: Company, session: AsyncSession) -> None:
  later, earlier = await company.year(2026), await company.year(2025)
  recorded = {"start": "2026-01-01", "end": "2026-12-31"}
  newest = await company.base(later, "Fortnox", '{"start": "2026-01-01", "end": "2026-12-31"}')
  oldest = await company.base(earlier, "Fortnox")
  # The base is a durable import that completed, never an append itself, a repair or another company's.
  await company.base(earlier, "Fortnox", day=3, base_import_id=oldest)
  await company.base(earlier, "Fortnox", day=4, job_kind="duplicate_repair")
  await company.base(earlier, "Fortnox", day=5, job_state="undone")
  other = Company(session, company.user_id, await insert_company(session, company.user_id))
  await other.base(await other.year(2024), "Fortnox")
  assert await company.years() == [
    SIEAppendYear(str(earlier), "2025", "2025-01-01", "2025-12-31", oldest, None),
    SIEAppendYear(str(later), "2026", "2026-01-01", "2026-12-31", newest, recorded),
  ]


async def test_leaves_out_a_closed_a_locked_and_an_externally_closed_year(company: Company) -> None:
  open_year = await company.year(2026)
  closed = [
    await company.year(2025, "is_closed = true, closed_at = now()"),
    await company.year(2024, "locked_at = '2025-03-01T10:00:00Z'"),
    await company.year(2023, "is_closed = true, closed_at = now(), closed_externally = true"),
  ]
  for period in (open_year, *closed):
    await company.base(period, "Fortnox")
  assert [year.fiscal_period_id for year in await company.years()] == [str(open_year)]


async def test_leaves_out_a_year_from_another_program(company: Company, monkeypatch: pytest.MonkeyPatch) -> None:
  await company.base(await company.year(2026), "Bokio")
  # Nothing from the program: the years are never read.
  monkeypatch.setattr(append, "_PERIOD_COLUMNS", "no_such_column")
  assert await company.years() == []


async def test_reads_the_newest_import_of_a_year(company: Company) -> None:
  year = await company.year(2026)
  await company.base(year, "Spiris Bokföring & Fakturering", day=2)
  await company.base(year, "Fortnox", day=1)
  assert await company.years() == []


async def test_raises_when_the_years_cannot_be_read(company: Company, monkeypatch: pytest.MonkeyPatch) -> None:
  await company.base(await company.year(2026), "Fortnox")
  monkeypatch.setattr(append, "_PERIOD_COLUMNS", "no_such_column")
  with pytest.raises(Exception, match="no_such_column"):
    await company.years()
