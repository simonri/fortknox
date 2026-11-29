"""Port of tests/pg/salary-run-payslip-sections-snapshot.pg.test.ts (the salary_runs payslip section snapshot of
20260930200000_payslip_section_visibility, 7 cases): a new run carries no snapshot; the snapshot is all-or-nothing and
never shows the breakdown without the employer cost (CHECK salary_runs_payslip_sections_snapshot_shape); once issued it
is written once (salary_runs_payslip_sections_write_once, kept SQL) while the run's other columns stay editable; and the
guarded first-issue update of issuePayslipSections matches nothing on an issued run.

- run: the six snapshot cases.
- dropped: 'issues every run that may have reached employees and leaves the rest' replays the one-time data backfill
  of the migration over existing runs. Fortknox starts fresh with a schema-only baseline (PLAN 1 Data), as
  test_pg_kontantmetod_cutoff_unique.py dropped its backfill cases.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import insert_company, insert_user, refused
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ISSUE = text("""
  UPDATE salary_runs
     SET payslip_sections_issued_at = now(), payslip_show_employer_cost = :employer_cost, payslip_show_breakdown = :breakdown
   WHERE id = :id AND payslip_sections_issued_at IS NULL
""")


async def _seed_run(session: AsyncSession, status: str = "approved") -> UUID:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  run_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO salary_runs (id, company_id, user_id, period_year, period_month, payment_date, status)
      VALUES (:id, :c, :u, 2026, 6, '2026-06-25', :s)
    """),
    {"id": run_id, "c": company_id, "u": user_id, "s": status},
  )
  return run_id


async def _snapshot(session: AsyncSession, run_id: UUID) -> dict[str, Any]:
  row = await session.execute(
    text("SELECT payslip_sections_issued_at, payslip_show_employer_cost, payslip_show_breakdown FROM salary_runs WHERE id = :id"), {"id": run_id}
  )
  return dict(row.mappings().one())


async def _issue(session: AsyncSession, run_id: UUID, employer_cost: bool, breakdown: bool) -> int:
  """The update issuePayslipSections sends: only a run without a snapshot matches."""
  result = await session.execute(ISSUE, {"id": run_id, "employer_cost": employer_cost, "breakdown": breakdown})
  return result.rowcount  # type: ignore[attr-defined]


class TestSalaryRunsPayslipSectionSnapshot:
  async def test_starts_unissued_all_three_columns_null(self, session: AsyncSession) -> None:
    run_id = await _seed_run(session)
    assert await _snapshot(session, run_id) == {"payslip_sections_issued_at": None, "payslip_show_employer_cost": None, "payslip_show_breakdown": None}

  async def test_refuses_a_partial_snapshot(self, session: AsyncSession) -> None:
    run_id = await _seed_run(session)
    async with refused(session) as issued_only:
      await session.execute(text("UPDATE salary_runs SET payslip_sections_issued_at = now() WHERE id = :id"), {"id": run_id})
    assert issued_only.sqlstate == "23514"
    async with refused(session) as flags_only:
      await session.execute(text("UPDATE salary_runs SET payslip_show_employer_cost = true, payslip_show_breakdown = true WHERE id = :id"), {"id": run_id})
    assert flags_only.sqlstate == "23514"

  async def test_refuses_a_snapshot_that_shows_the_breakdown_without_the_employer_cost(self, session: AsyncSession) -> None:
    run_id = await _seed_run(session)
    async with refused(session) as refusal:
      await _issue(session, run_id, False, True)
    assert refusal.sqlstate == "23514"

  async def test_keeps_a_run_sent_with_sections_shown_a_later_issue_matches_nothing(self, session: AsyncSession) -> None:
    run_id = await _seed_run(session)
    assert await _issue(session, run_id, True, True) == 1
    first = await _snapshot(session, run_id)

    assert await _issue(session, run_id, False, False) == 0
    assert await _snapshot(session, run_id) == first
    assert first["payslip_show_employer_cost"] is True
    assert first["payslip_show_breakdown"] is True

  async def test_refuses_any_change_to_an_issued_snapshot_for_any_caller(self, session: AsyncSession) -> None:
    run_id = await _seed_run(session)
    await _issue(session, run_id, True, False)

    for statement in (
      "UPDATE salary_runs SET payslip_show_employer_cost = false, payslip_show_breakdown = false WHERE id = :id",
      "UPDATE salary_runs SET payslip_sections_issued_at = NULL, payslip_show_employer_cost = NULL, payslip_show_breakdown = NULL WHERE id = :id",
      "UPDATE salary_runs SET payslip_sections_issued_at = now() + interval '1 day' WHERE id = :id",
    ):
      async with refused(session) as refusal:
        await session.execute(text(statement), {"id": run_id})
      assert refusal.sqlstate == "23514"

    after = await _snapshot(session, run_id)
    assert after["payslip_show_employer_cost"] is True
    assert after["payslip_show_breakdown"] is False

  async def test_leaves_the_rest_of_an_issued_run_editable(self, session: AsyncSession) -> None:
    run_id = await _seed_run(session)
    await _issue(session, run_id, True, True)

    await session.execute(text("UPDATE salary_runs SET status = 'paid', notes = 'betald' WHERE id = :id"), {"id": run_id})
    row = await session.execute(text("SELECT status, notes FROM salary_runs WHERE id = :id"), {"id": run_id})
    assert dict(row.mappings().one()) == {"status": "paid", "notes": "betald"}
