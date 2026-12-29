"""Port of tests/pg/sie-import-replace-linked-year.pg.test.ts: an SIE import replaces an empty, open räkenskapsår that
overlaps the file's when the next year is linked to it (previous_period_id), against the real foreign key and every
fiscal_periods trigger. No guard on the table covers previous_period_id, so whatever state the next year is in the import
clears the link, replaces the empty year and points the next year at the file's year: what the parse preview promised.

RLS and the PostgREST shim have no counterpart; the doors run with the member signed in."""

from datetime import date
from typing import Any

import pytest
from api.sie.import_fiscal_year import ensure_sie_fiscal_period, precheck_fiscal_period
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_company, insert_company_member, insert_fiscal_period, insert_posted_journal_entry, insert_user
from api.tests.import_export.sie_job_kit import rows
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

STATES = {
  "open": None,
  "klarmarkerat": "is_closed = true, closed_at = now(), closed_externally = true, locked_at = now()",
  "locked": "locked_at = now()",
  "closed with a bokslut": "closing_entry_id = :bokslut, locked_at = now(), is_closed = true, closed_at = now()",
}


async def years_of(session: AsyncSession, s: Seeded) -> list[dict[str, Any]]:
  return await rows(
    session,
    """SELECT id::text AS id, period_start::text AS period_start, period_end::text AS period_end, previous_period_id::text AS previous_period_id,
              is_closed, closed_externally, locked_at IS NOT NULL AS locked, closing_entry_id
         FROM fiscal_periods WHERE company_id = :c ORDER BY period_start""",
    c=s.company_id,
  )


@pytest.mark.parametrize("state", STATES)
async def test_replaces_the_empty_year_and_links_the_next_year_to_the_files_year(session: AsyncSession, state: str) -> None:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  await insert_company_member(session, company_id, user_id, "owner")
  empty, following = [
    await insert_fiscal_period(session, user_id, company_id, name=f"Räkenskapsår {year}", period_start=date(year, 1, 1), period_end=date(year, 12, 31))
    for year in (2024, 2025)
  ]
  s = Seeded(user_id, company_id, following)
  await session.execute(text("UPDATE fiscal_periods SET previous_period_id = :e WHERE id = :n"), {"e": empty, "n": following})
  change = STATES[state]
  if change is not None:
    params: dict[str, Any] = {"n": following}
    if ":bokslut" in change:
      params["bokslut"] = await insert_posted_journal_entry(
        session,
        s,
        voucher_number=9001,
        entry_date=date(2025, 12, 31),
        description="Årsbokslut 2025",
        source_type="year_end",
        lines=(Line("3001", debit_amount=1000), Line("2099", credit_amount=1000)),
      )
    await session.execute(text(f"UPDATE fiscal_periods SET {change} WHERE id = :n"), params)
  next_before = (await years_of(session, s))[1]

  # The förlängt first year in the file (18 months) overlaps the empty 2024.
  async with as_user(session, user_id, company_id):
    assert await precheck_fiscal_period(session, company_id, "2023-07-01", "2024-12-31") == {"verdict": "create", "replacesEmptyPeriodId": str(empty)}
    file_year = await ensure_sie_fiscal_period(session, company_id, "2023-07-01", "2024-12-31")

  assert file_year != str(empty)
  years = await years_of(session, s)
  assert [(year["id"], year["period_start"], year["period_end"], year["previous_period_id"]) for year in years] == [
    (file_year, "2023-07-01", "2024-12-31", None),
    (str(following), "2025-01-01", "2025-12-31", file_year),
  ]
  # Only the link moved: the next year keeps its close, lock and bokslut.
  assert years[1] == {**next_before, "previous_period_id": file_year}
