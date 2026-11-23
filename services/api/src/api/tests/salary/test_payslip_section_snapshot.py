"""Port of src/lib/salary/payslips/__tests__/section-snapshot.test.ts (8 cases): the payslip sections fixed on a run
the first time its payslips go to employees (BFL 7 kap. 1 §).

The TS queued Supabase results; here every case runs on real salary_runs rows. "No calls" is the table renamed away
with the answer still coming back; the concurrent issue is a run whose stored snapshot the caller's copy does not
have yet; a failed write is the table refusing the update, a failed re-read a run that is not there.
"""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.salary.payslips.section_snapshot import is_payslip_issuable_status, issue_payslip_sections, payslip_section_snapshot_row
from api.tests.salary.conftest import insert_run, refuse, rename_table, row
from sqlalchemy.ext.asyncio import AsyncSession

SHOWN = {"salary_payslip_show_employer_cost": True, "salary_payslip_show_breakdown": True}
HIDDEN = {"salary_payslip_show_employer_cost": False, "salary_payslip_show_breakdown": False}
ISSUED_SHOWN: dict[str, Any] = {
  "payslip_sections_issued_at": "2026-06-24T08:00:00.000Z",
  "payslip_show_employer_cost": True,
  "payslip_show_breakdown": True,
}
NOT_ISSUED: dict[str, Any] = {"payslip_sections_issued_at": None, "payslip_show_employer_cost": None, "payslip_show_breakdown": None}

ISSUED_AT = datetime(2026, 6, 24, 8, 0, tzinfo=UTC)


def _instant(value: str) -> datetime:
  return datetime.fromisoformat(value.replace("Z", "+00:00"))


class TestPayslipSectionSnapshotRow:
  def test_stores_the_effective_sections_the_breakdown_goes_with_the_employer_cost(self) -> None:
    snapshot = payslip_section_snapshot_row({"salary_payslip_show_employer_cost": False, "salary_payslip_show_breakdown": True}, "2026-06-24T08:00:00.000Z")
    assert snapshot == {
      "payslip_sections_issued_at": "2026-06-24T08:00:00.000Z",
      "payslip_show_employer_cost": False,
      "payslip_show_breakdown": False,
    }

  def test_stores_both_sections_shown_for_a_company_without_a_settings_row(self) -> None:
    snapshot = payslip_section_snapshot_row(None, "2026-06-24T08:00:00.000Z")
    assert snapshot["payslip_show_employer_cost"] is True
    assert snapshot["payslip_show_breakdown"] is True


class TestIsPayslipIssuableStatus:
  def test_issues_only_runs_whose_payslips_are_final(self) -> None:
    assert all(is_payslip_issuable_status(s) for s in ("approved", "paid", "booked"))
    assert not any(is_payslip_issuable_status(s) for s in ("draft", "review", "corrected"))


@pytest.mark.asyncio
class TestIssuePayslipSections:
  async def test_writes_the_current_switches_on_the_first_issue_of_an_approved_run_only_where_no_snapshot_exists(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id = await insert_run(session, company, user.id, status="approved")
    outcome = await issue_payslip_sections(session, company_id=company, run={"id": run_id, "status": "approved", **NOT_ISSUED}, settings=HIDDEN)

    stored = await row(session, "salary_runs", run_id)
    assert stored["payslip_sections_issued_at"] is not None
    assert stored["payslip_show_employer_cost"] is False
    assert stored["payslip_show_breakdown"] is False
    assert outcome.ok is True
    assert outcome.snapshot["payslip_show_employer_cost"] is False
    assert outcome.snapshot["payslip_show_breakdown"] is False
    assert _instant(outcome.snapshot["payslip_sections_issued_at"]) == stored["payslip_sections_issued_at"]

  async def test_never_overwrites_the_snapshot_of_a_run_already_issued_a_later_issue_returns_it_untouched(self, session: AsyncSession, company: UUID) -> None:
    await rename_table(session, "salary_runs")
    outcome = await issue_payslip_sections(session, company_id=company, run={"id": "run-1", "status": "booked", **ISSUED_SHOWN}, settings=HIDDEN)
    assert outcome.ok is True
    assert outcome.snapshot == ISSUED_SHOWN

  async def test_returns_what_the_winning_issue_stored_when_a_concurrent_issue_got_there_first(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(
      session, company, user.id, status="paid", payslip_sections_issued_at=ISSUED_AT, payslip_show_employer_cost=True, payslip_show_breakdown=True
    )
    outcome = await issue_payslip_sections(session, company_id=company, run={"id": run_id, "status": "paid", **NOT_ISSUED}, settings=HIDDEN)
    assert outcome.ok is True
    assert outcome.snapshot["payslip_show_employer_cost"] is True
    assert outcome.snapshot["payslip_show_breakdown"] is True
    assert _instant(outcome.snapshot["payslip_sections_issued_at"]) == ISSUED_AT
    stored = await row(session, "salary_runs", run_id)
    assert (stored["payslip_sections_issued_at"], stored["payslip_show_employer_cost"]) == (ISSUED_AT, True)

  async def test_fixes_nothing_on_a_run_that_is_still_being_calculated_its_copy_follows_the_live_switches(self, session: AsyncSession, company: UUID) -> None:
    await rename_table(session, "salary_runs")
    for status in ("draft", "review"):
      outcome = await issue_payslip_sections(session, company_id=company, run={"id": "run-1", "status": status, **NOT_ISSUED}, settings=SHOWN)
      assert outcome.ok is True
      assert outcome.snapshot == NOT_ISSUED

  async def test_fails_closed_when_the_write_or_the_re_read_fails(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id, status="approved")
    await refuse(session, "salary_runs", when="BEFORE UPDATE", message="timeout")
    failed_write = await issue_payslip_sections(session, company_id=company, run={"id": run_id, "status": "approved", **NOT_ISSUED}, settings=SHOWN)
    assert failed_write.ok is False

    missing = await issue_payslip_sections(session, company_id=company, run={"id": uuid4(), "status": "approved", **NOT_ISSUED}, settings=SHOWN)
    assert missing.ok is False
