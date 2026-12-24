"""Port of src/lib/salary/__tests__/mark-paid.test.ts (11 cases): approved -> paid behind the v1 verb
POST /salary-runs/{id}/mark-paid and the MCP tool gnubok_mark_salary_run_paid. Only an approved run moves, the write
is guarded against a concurrent transition, and a dry run writes nothing. A payment date still ahead needs the caller's
confirmation (crm#1216).

The TS asserted the mock's filter calls; here the runs are real rows and the same contract is asserted on the
database: another company's run is not found, a refused or previewed run keeps its status, the update is filtered on
status approved (a run that moved on between the read and the write is a zero-row update), and database errors reach
the door with their SQLSTATE.
"""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from api.accounts.ops import sqlstate
from api.models.user import User
from api.salary import mark_paid, payout_date
from api.salary.mark_paid import mark_salary_run_paid
from api.tests.salary.conftest import insert_run, refuse, rename_table, row, skip_writes
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def approved_run(session: AsyncSession, company: UUID, user: User, **values: Any) -> UUID:
  return await insert_run(
    session, company, user.id, period_month=9, payment_date="2026-09-25", status=values.pop("status", "approved"), total_net=26800, **values
  )


class TestMarkSalaryRunPaid:
  async def test_answers_salary_run_not_found_for_a_run_outside_the_company(self, session: AsyncSession, user: User, company: UUID) -> None:
    other = await make_company(session, user, active=False)
    run_id = await approved_run(session, other, user)
    assert await mark_salary_run_paid(session, company_id=company, salary_run_id=str(run_id)) == {"ok": False, "code": "SALARY_RUN_NOT_FOUND"}
    assert (await row(session, "salary_runs", run_id))["status"] == "approved"

  async def test_refuses_a_run_that_is_not_approved_naming_its_status(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await approved_run(session, company, user, status="review")
    assert await mark_salary_run_paid(session, company_id=company, salary_run_id=str(run_id)) == {
      "ok": False,
      "code": "SALARY_RUN_MARK_PAID_NOT_APPROVED",
      "details": {"current_status": "review"},
    }
    stored = await row(session, "salary_runs", run_id)
    assert (stored["status"], stored["paid_at"]) == ("review", None)

  async def test_previews_the_transition_on_a_dry_run_and_writes_nothing(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await approved_run(session, company, user)

    result = await mark_salary_run_paid(session, company_id=company, salary_run_id=str(run_id), dry_run=True)

    assert result == {
      "ok": True,
      "dryRun": True,
      "preview": {
        "salary_run_id": str(run_id),
        "would_advance_status_from": "approved",
        "would_advance_status_to": "paid",
        "period_year": 2026,
        "period_month": 9,
        "payment_date": "2026-09-25",
        "total_net": 26800,
        "note": "Records that the salaries were paid. Nothing is booked and no payment is made.",
      },
    }
    stored = await row(session, "salary_runs", run_id)
    assert (stored["status"], stored["paid_at"]) == ("approved", None)

  async def test_moves_an_approved_run_to_paid_with_the_server_clock(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await approved_run(session, company, user)
    before = datetime.now(UTC)

    result = await mark_salary_run_paid(session, company_id=company, salary_run_id=str(run_id))

    assert result["ok"] is True
    data = result["data"]
    assert list(data) == ["id", "status", "paid_at"]
    assert (data["id"], data["status"]) == (str(run_id), "paid")
    stored = await row(session, "salary_runs", run_id)
    assert stored["status"] == "paid"
    assert before <= stored["paid_at"] <= datetime.now(UTC)

  async def test_reports_a_run_that_moved_on_between_the_read_and_the_write_as_a_race(
    self, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    run_id = await approved_run(session, company, user)
    read = mark_paid.select_rows

    async def read_then_book(*args: Any, **kwargs: Any) -> Any:
      """The read sees the run approved; a concurrent request books it before the write."""
      result = await read(*args, **kwargs)
      await session.execute(text("UPDATE salary_runs SET status = 'booked' WHERE id = :r"), {"r": run_id})
      return result

    monkeypatch.setattr(mark_paid, "select_rows", read_then_book)
    assert await mark_salary_run_paid(session, company_id=company, salary_run_id=str(run_id)) == {
      "ok": False,
      "code": "SALARY_RUN_MARK_PAID_NOT_APPROVED",
      "details": {"reason": "race"},
    }
    # The write never overwrote what the run moved on to.
    stored = await row(session, "salary_runs", run_id)
    assert (stored["status"], stored["paid_at"]) == ("booked", None)

  async def test_reports_a_zero_row_update_as_a_race(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await approved_run(session, company, user)
    await skip_writes(session, "salary_runs")
    result = await mark_salary_run_paid(session, company_id=company, salary_run_id=str(run_id))
    assert result == {"ok": False, "code": "SALARY_RUN_MARK_PAID_NOT_APPROVED", "details": {"reason": "race"}}

  async def test_hands_database_errors_to_the_door(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await approved_run(session, company, user)
    await refuse(session, "salary_runs", when="BEFORE UPDATE", message="deadlock detected", errcode="40P01")
    write = await mark_salary_run_paid(session, company_id=company, salary_run_id=str(run_id))
    assert (write["ok"], write["code"], sqlstate(write["error"])) == (False, "UNKNOWN_ERROR", "40P01")

    await rename_table(session, "salary_runs")
    read = await mark_salary_run_paid(session, company_id=company, salary_run_id=str(run_id))
    assert (read["ok"], read["code"], sqlstate(read["error"])) == (False, "UNKNOWN_ERROR", "42P01")


class TestMarkSalaryRunPaidWithThePaymentDateStillAhead:
  """crm#1216. The Swedish calendar day is pinned where the refusal reads it."""

  AHEAD = {"payment_date": "2026-10-23", "period_month": 10}

  @pytest.fixture(autouse=True)
  def _today(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(payout_date, "today_iso_stockholm", lambda: "2026-10-15")

  async def ahead_run(self, session: AsyncSession, company: UUID, user: User, total_net: int = 26800) -> UUID:
    return await insert_run(session, company, user.id, status="approved", total_net=total_net, **self.AHEAD)

  async def test_refuses_without_the_confirmation_and_writes_nothing(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await self.ahead_run(session, company, user)
    assert await mark_salary_run_paid(session, company_id=company, salary_run_id=str(run_id)) == {
      "ok": False,
      "code": "SALARY_RUN_PAYMENT_DATE_AHEAD_UNCONFIRMED",
      "details": {"payment_date": "2026-10-23", "today": "2026-10-15"},
    }
    stored = await row(session, "salary_runs", run_id)
    assert (stored["status"], stored["paid_at"]) == ("approved", None)

  async def test_refuses_on_a_dry_run_too_so_an_mcp_stage_fails_before_it_reaches_the_approver(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await self.ahead_run(session, company, user)
    result = await mark_salary_run_paid(session, company_id=company, salary_run_id=str(run_id), dry_run=True)
    assert (result["ok"], result["code"]) == (False, "SALARY_RUN_PAYMENT_DATE_AHEAD_UNCONFIRMED")

  async def test_marks_a_confirmed_run_paid(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await self.ahead_run(session, company, user)
    result = await mark_salary_run_paid(session, company_id=company, salary_run_id=str(run_id), confirm_payment_date_ahead=True)
    assert (result["ok"], result["data"]["status"]) == (True, "paid")
    assert (await row(session, "salary_runs", run_id))["status"] == "paid"

  async def test_needs_no_confirmation_for_a_run_with_nothing_paid_out(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await self.ahead_run(session, company, user, total_net=0)
    assert (await mark_salary_run_paid(session, company_id=company, salary_run_id=str(run_id)))["ok"] is True
    assert (await row(session, "salary_runs", run_id))["status"] == "paid"

  async def test_needs_no_confirmation_on_the_payment_date_itself(
    self, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(payout_date, "today_iso_stockholm", lambda: "2026-10-23")
    run_id = await self.ahead_run(session, company, user)
    assert (await mark_salary_run_paid(session, company_id=company, salary_run_id=str(run_id)))["ok"] is True
    assert (await row(session, "salary_runs", run_id))["status"] == "paid"
