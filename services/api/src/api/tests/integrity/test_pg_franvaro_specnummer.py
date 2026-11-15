"""Port of src/lib/salary/__tests__/franvaro-specnummer.pg.test.ts.

The BEFORE INSERT/UPDATE triggers on salary_absence_days (assign_franvaro_specifikationsnummer[_on_update], kept as
sql_integrity) mint the per-(employee, year-month) frånvaro specifikationsnummer for parental and vab days and write
an audit row into salary_absence_franvaro_audit. Accounted's regression (register_absence 500 for föräldraledighet/VAB)
was the invoker function hitting the policy-less audit table; both functions became SECURITY DEFINER with a pinned
search_path. The inserts run as the user (as_user), as Accounted's withUserContext did.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import Seeded, as_user, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def _insert_employee(session: AsyncSession, seeded: Seeded) -> UUID:
  employee_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO employees
        (id, user_id, company_id, first_name, last_name, personnummer, personnummer_last4, employment_start, monthly_salary, tax_table_number)
      VALUES (:id, :u, :c, 'Test', 'Person', '199001011234', '1234', '2026-01-01', 30000, 32)
    """),
    {"id": employee_id, "u": seeded.user_id, "c": seeded.company_id},
  )
  return employee_id


async def _insert_absence_day(session: AsyncSession, company_id: UUID, employee_id: UUID, day: str, absence_type: str) -> tuple[UUID, int | None]:
  row = (
    await session.execute(
      text("""
        INSERT INTO salary_absence_days (company_id, employee_id, absence_date, absence_type, hours)
        VALUES (:c, :e, :d, :t, 8)
        RETURNING id, franvaro_specifikationsnummer
      """),
      {"c": company_id, "e": employee_id, "d": date.fromisoformat(day), "t": absence_type},
    )
  ).one()
  return row[0], row[1]


async def _read_audit(session: AsyncSession, employee_id: UUID) -> list[dict[str, Any]]:
  rows = (
    await session.execute(
      text("""
        SELECT absence_day_id, year_month, new_specifikationsnummer, trigger_op
          FROM salary_absence_franvaro_audit WHERE employee_id = :e
         ORDER BY assigned_at, new_specifikationsnummer
      """),
      {"e": employee_id},
    )
  ).mappings()
  return [dict(row) for row in rows]


async def test_parental_insert_as_the_user_mints_the_shared_per_month_sequence_and_audit_rows(session: AsyncSession) -> None:
  a = await seed_company(session)
  emp = await _insert_employee(session, a)

  async with as_user(session, a.user_id, a.company_id):
    day1 = await _insert_absence_day(session, a.company_id, emp, "2026-03-02", "parental")
    assert day1[1] == 1
    day2 = await _insert_absence_day(session, a.company_id, emp, "2026-03-03", "parental")
    assert day2[1] == 2
    # vab shares the same per-(employee, year-month) sequence.
    vab_day = await _insert_absence_day(session, a.company_id, emp, "2026-03-04", "vab")
    assert vab_day[1] == 3
    # A different month restarts the sequence.
    april_day = await _insert_absence_day(session, a.company_id, emp, "2026-04-01", "parental")
    assert april_day[1] == 1

    audit = await _read_audit(session, emp)
    assert len(audit) == 4
    assert all(r["trigger_op"] == "insert" for r in audit)
    march = [r for r in audit if r["year_month"] == "2026-03"]
    assert [r["new_specifikationsnummer"] for r in march] == [1, 2, 3]
    assert [r["absence_day_id"] for r in march] == [day1[0], day2[0], vab_day[0]]
    april = [r for r in audit if r["year_month"] == "2026-04"]
    assert [r["new_specifikationsnummer"] for r in april] == [1]


async def test_sick_days_skip_the_trigger_no_specnummer_no_audit_row(session: AsyncSession) -> None:
  a = await seed_company(session)
  emp = await _insert_employee(session, a)
  async with as_user(session, a.user_id, a.company_id):
    sick_day = await _insert_absence_day(session, a.company_id, emp, "2026-03-02", "sick")
    assert sick_day[1] is None
    assert await _read_audit(session, emp) == []


async def test_upsert_retry_is_idempotent_specnummer_unchanged(session: AsyncSession) -> None:
  a = await seed_company(session)
  emp = await _insert_employee(session, a)
  async with as_user(session, a.user_id, a.company_id):
    day1 = await _insert_absence_day(session, a.company_id, emp, "2026-03-02", "parental")
    assert day1[1] == 1
    # The upsert lib/salary/absence.ts sends: payload columns land in SET, the specnummer is never touched.
    retry = (
      await session.execute(
        text("""
          INSERT INTO salary_absence_days (company_id, employee_id, absence_date, absence_type, hours)
          VALUES (:c, :e, '2026-03-02', 'parental', 4)
          ON CONFLICT (employee_id, absence_date, absence_type) DO UPDATE SET hours = EXCLUDED.hours
          RETURNING franvaro_specifikationsnummer
        """),
        {"c": a.company_id, "e": emp},
      )
    ).scalar_one()
    assert retry == 1


async def test_both_trigger_functions_are_security_definer_with_a_pinned_search_path(session: AsyncSession) -> None:
  rows = (
    await session.execute(
      text("""
        SELECT proname, prosecdef, proconfig FROM pg_proc
         WHERE proname IN ('assign_franvaro_specifikationsnummer', 'assign_franvaro_specifikationsnummer_on_update')
      """)
    )
  ).all()
  assert len(rows) == 2
  for _, prosecdef, proconfig in rows:
    assert prosecdef is True
    assert "search_path=public, pg_temp" in (proconfig or [])
