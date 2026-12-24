"""Port of src/lib/salary/__tests__/late-days.test.ts (21 cases): the reading rule for late days, and
late_absence_refusal in derive_absence_line_items, which names the late days the engine cannot price as a run's own.

The TS queued Supabase results and asserted each query's filters; here the reads run on real rows, and a filter is
asserted by rows of another company, employee, period or run that must not reach the answer. "Without a query" is a
call with no session at all."""

from datetime import date
from typing import Any

import pytest
from api.salary.derive_absence_line_items import EmployeeAbsenceRows, late_absence_refusal
from api.salary.late_days import (
  correction_period_filed,
  describe_late_dates,
  late_day_reader_run_ids,
  late_days_carried_to,
  late_days_suffix,
  register_row_read_by_run,
  run_is_settled,
  run_of_payslip,
)
from api.tax import service as tax_service
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.salary.conftest import insert_row, rename_table
from api.tests.salary.owner_fakes import is_swedish_holiday_iso
from api.tests.salary.payroll_fixtures import PayrollDb, Row, absence, draft_run, employee, payroll_db, roster_row, worked
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text

__all__ = ["payroll_db"]

NO_SESSION: Any = None


@pytest.fixture(autouse=True)
def _holidays(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_if_stubbed(monkeypatch, tax_service, "is_swedish_holiday_iso", is_swedish_holiday_iso)


class TestRunIsSettled:
  def test_is_paid_booked_corrected_since_included_or_declared(self) -> None:
    assert run_is_settled({"status": "paid"})
    assert run_is_settled({"status": "booked"})
    assert run_is_settled({"status": "corrected"})
    assert run_is_settled({"status": "approved", "agi_submitted_at": "2026-11-09T16:33:59Z"})
    assert not run_is_settled({"status": "approved", "agi_submitted_at": None})
    assert not run_is_settled({"status": "review"})
    assert not run_is_settled({"status": "draft"})


NOVEMBER = {"period_year": 2026, "period_month": 11, "payment_date": "2026-11-25"}


async def _declare(db: PayrollDb, status: str, month: int = 11) -> None:
  await db.session.execute(
    text(
      "INSERT INTO agi_declarations (company_id, user_id, period_year, period_month, xml_content, status, individuppgifter) "
      + "VALUES (:c, :u, 2026, :m, '<x/>', :s, '[]')"
    ),
    {"c": db.company_id, "u": db.user.id, "m": month, "s": status},
  )


async def _agi_deadline(db: PayrollDb, *, period: str = "2026-11", **values: Any) -> None:
  await insert_row(
    db.session,
    "deadlines",
    {
      "company_id": db.company_id,
      "user_id": db.user.id,
      "title": "AGI",
      "due_date": date(2026, 12, 12),
      "deadline_type": "tax",
      "tax_deadline_type": "arbetsgivardeklaration",
      "tax_period": period,
      "is_completed": True,
      **values,
    },
  )


@pytest.mark.asyncio
class TestCorrectionPeriodFiled:
  async def test_answers_from_a_receipt_anywhere_in_the_chain_it_corrects_without_a_query(self) -> None:
    original = {"id": "r1", "agi_submitted_at": "2026-12-08T10:00:00Z", "corrects_run_id": None, **NOVEMBER}
    first = {"id": "r2", "agi_submitted_at": None, "corrects_run_id": "r1", **NOVEMBER}
    second = {"id": "r3", "agi_submitted_at": None, "corrects_run_id": "r2", **NOVEMBER}
    assert await correction_period_filed(NO_SESSION, "c", second, [original, first, second]) == {"ok": True, "filed": True}

  async def test_reads_the_declaration_and_the_agi_deadline_of_the_period_it_declares_the_payout_month(self, payroll_db: PayrollDb) -> None:
    correction = {"id": "r2", "corrects_run_id": "r1", "period_year": 2026, "period_month": 10, "payment_date": "2026-11-25"}

    async def filed() -> dict[str, Any]:
      return await correction_period_filed(payroll_db.session, payroll_db.company_id, correction, [{"id": "r1"}, correction])

    await _declare(payroll_db, "generated")
    await _agi_deadline(payroll_db, is_completed=False)
    # The pay period's own month, another tax and a dismissed deadline say nothing about November.
    await _declare(payroll_db, "submitted", month=10)
    await _agi_deadline(payroll_db, period="2026-10")
    await _agi_deadline(payroll_db, tax_deadline_type="moms_monthly")
    await _agi_deadline(payroll_db, dismissed_at=date(2026, 12, 1))
    assert await filed() == {"ok": True, "filed": False}

    await payroll_db.session.execute(text("UPDATE agi_declarations SET status = 'submitted' WHERE period_month = 11"))
    assert await filed() == {"ok": True, "filed": True}

  @pytest.mark.parametrize(
    ("status", "deadline_done", "expected"),
    [
      ("pending_signature", False, True),
      ("submitted", False, True),
      ("accepted", False, True),
      ("exported", False, False),
      (None, True, True),
      (None, False, False),
    ],
  )
  async def test_which_declarations_and_deadlines_are_filed(self, payroll_db: PayrollDb, status: str | None, deadline_done: bool, expected: bool) -> None:
    if status:
      await _declare(payroll_db, status)
    if deadline_done:
      await _agi_deadline(payroll_db)
    correction = {"id": "r2", "corrects_run_id": "r1", **NOVEMBER}
    assert await correction_period_filed(payroll_db.session, payroll_db.company_id, correction, [correction]) == {"ok": True, "filed": expected}

  async def test_reports_a_failed_read_and_ends_on_a_chain_that_loops(self, payroll_db: PayrollDb) -> None:
    await rename_table(payroll_db.session, "agi_declarations")
    a = {"id": "a", "corrects_run_id": "b", **NOVEMBER}
    b = {"id": "b", "corrects_run_id": "a", **NOVEMBER}
    result = await correction_period_filed(payroll_db.session, payroll_db.company_id, a, [a, b])
    assert result["ok"] is False
    assert "agi_declarations" in result["message"]


def _run(run_id: str, month: int = 11, **fields: Any) -> Row:
  return draft_run(run_id, 2026, month, f"2026-{month:02d}-25", **fields)


CORRECTED = {"status": "corrected"}


@pytest.mark.asyncio
class TestLateDaysCarriedTo:
  async def test_reads_both_registers_for_the_runs_company_and_employee_scoped_and_merges_the_dates(self, payroll_db: PayrollDb) -> None:
    def carried(rows: list[Row], run_id: str) -> list[Row]:
      return [{**row, "carried_to_run_id": run_id} for row in rows]

    await payroll_db.seed(
      {
        "employees": [employee("emp-1"), employee("emp-2")],
        "salary_runs": [_run("run-nov-original", **CORRECTED), _run("run-nov", is_correction=True, corrects_run_id="run-nov-original"), _run("run-dec", 12)],
        "salary_absence_days": [
          *carried(absence("emp-1", [("2026-10-20", "vab")]), "run-nov"),
          *carried(absence("emp-1", [("2026-10-19", "vab")]), "run-nov-original"),
          *carried(absence("emp-1", [("2026-10-21", "vab")]), "run-dec"),
          *carried(absence("emp-2", [("2026-10-22", "vab")]), "run-nov"),
          *absence("emp-1", [("2026-11-02", "vab")]),
        ],
        "salary_worked_days": carried(worked("emp-1", [("2026-10-19", 4)]), "run-nov"),
      }
    )
    emp, runs = payroll_db.id_of("emp-1"), [payroll_db.id_of("run-nov"), payroll_db.id_of("run-nov-original")]
    result = await late_days_carried_to(payroll_db.session, payroll_db.company_id, emp, runs)
    assert result == {"ok": True, "dates": ["2026-10-19", "2026-10-20"]}
    other_company = await make_company(payroll_db.session, payroll_db.user)
    assert await late_days_carried_to(payroll_db.session, other_company, emp, runs) == {"ok": True, "dates": []}

  async def test_asks_nothing_without_runs_and_reports_a_failed_read(self, payroll_db: PayrollDb) -> None:
    emp = payroll_db.id_of("emp-1")
    assert await late_days_carried_to(NO_SESSION, payroll_db.company_id, emp, []) == {"ok": True, "dates": []}
    await rename_table(payroll_db.session, "salary_worked_days")
    result = await late_days_carried_to(payroll_db.session, payroll_db.company_id, emp, [payroll_db.id_of("run-nov")])
    assert result["ok"] is False
    assert "salary_worked_days" in result["message"]


class TestRegisterRowReadByRun:
  def test_a_carried_row_belongs_only_to_the_run_it_is_carried_to_any_other_to_its_window(self) -> None:
    assert register_row_read_by_run({"carried_to_run_id": "run-nov"}, ["run-nov"], False) is True
    assert register_row_read_by_run({"carried_to_run_id": "run-nov"}, ["run-oct"], True) is False
    assert register_row_read_by_run({"carried_to_run_id": None}, ["run-oct"], True) is True
    assert register_row_read_by_run({}, ["run-oct"], False) is False


@pytest.mark.asyncio
class TestLateDayReaderRunIds:
  async def test_an_ordinary_run_reads_its_own_late_days_without_a_query(self) -> None:
    assert await late_day_reader_run_ids(NO_SESSION, "c", {"id": "run-1", "corrects_run_id": None}) == ["run-1"]

  async def test_a_correction_run_reads_the_late_days_of_every_run_it_corrects_nearest_first(self, payroll_db: PayrollDb) -> None:
    await payroll_db.seed({"salary_runs": [_run("run-a", **CORRECTED), _run("run-b", is_correction=True, corrects_run_id="run-a", **CORRECTED)]})
    run_c = {"id": payroll_db.id_of("run-c"), "corrects_run_id": payroll_db.id_of("run-b")}
    assert payroll_db.named(await late_day_reader_run_ids(payroll_db.session, payroll_db.company_id, run_c)) == ["run-c", "run-b", "run-a"]
    # Another company's runs are nobody's chain.
    other_company = await make_company(payroll_db.session, payroll_db.user)
    with pytest.raises(RuntimeError, match="not found"):
      await late_day_reader_run_ids(payroll_db.session, other_company, run_c)

  async def test_throws_on_a_chain_that_loops_or_a_corrected_run_it_cannot_read(self, payroll_db: PayrollDb) -> None:
    await payroll_db.seed({"salary_runs": [_run("run-c", **CORRECTED), _run("run-b", is_correction=True, corrects_run_id="run-c", **CORRECTED)]})
    run_b, run_c = payroll_db.id_of("run-b"), payroll_db.id_of("run-c")
    with pytest.raises(RuntimeError, match="does not end"):
      await late_day_reader_run_ids(payroll_db.session, payroll_db.company_id, {"id": run_c, "corrects_run_id": run_b})
    with pytest.raises(RuntimeError, match="not found"):
      await late_day_reader_run_ids(payroll_db.session, payroll_db.company_id, {"id": run_c, "corrects_run_id": payroll_db.id_of("run-x")})


@pytest.mark.asyncio
class TestRunOfPayslip:
  async def test_answers_the_payslips_run_and_null_without_one_or_when_it_cannot_be_read(self, payroll_db: PayrollDb) -> None:
    session, company = payroll_db.session, payroll_db.company_id
    assert await run_of_payslip(NO_SESSION, company, None) is None

    emp = employee("emp-1")
    payslip = roster_row("run-nov", emp)
    await payroll_db.seed({"employees": [emp], "salary_runs": [_run("run-nov")], "salary_run_employees": [payslip]})
    sre = payroll_db.id_of(payslip["id"])
    assert payroll_db.named(await run_of_payslip(session, company, sre)) == "run-nov"
    assert await run_of_payslip(session, await make_company(session, payroll_db.user), sre) is None

    await rename_table(session, "salary_run_employees")
    assert await run_of_payslip(session, company, sre) is None

  async def test_answers_null_for_a_corrections_payslip(self, payroll_db: PayrollDb) -> None:
    """A click in its calendar does not name the correction."""
    emp = employee("emp-1")
    correction, ordinary = roster_row("run-nov-correction", emp), roster_row("run-dec", emp)
    await payroll_db.seed(
      {
        "employees": [emp],
        "salary_runs": [_run("run-nov", **CORRECTED), _run("run-nov-correction", is_correction=True, corrects_run_id="run-nov"), _run("run-dec", 12)],
        "salary_run_employees": [correction, ordinary],
      }
    )
    runs = [await run_of_payslip(payroll_db.session, payroll_db.company_id, payroll_db.id_of(sre["id"])) for sre in (correction, ordinary)]
    assert payroll_db.named(runs) == [None, "run-dec"]


class TestDescribeLateDates:
  def test_joins_consecutive_days_across_weekends_and_public_holidays_and_lists_the_rest(self) -> None:
    assert describe_late_dates(["2026-10-12", "2026-10-13"]) == "2026-10-12 till 2026-10-13"
    # Friday to Monday: the weekend does not break the span.
    assert describe_late_dates(["2026-10-16", "2026-10-19"]) == "2026-10-16 till 2026-10-19"
    # A working day between: two spans.
    assert describe_late_dates(["2026-10-05", "2026-10-07"]) == "2026-10-05, 2026-10-07"
    # Christmas Eve to the 28th: Christmas Day, Boxing Day and the weekend are no working days.
    assert describe_late_dates(["2026-12-23", "2026-12-28"]) == "2026-12-23 till 2026-12-28"
    assert describe_late_dates(["2026-10-07", "2026-10-05", "2026-10-05"]) == "2026-10-05, 2026-10-07"

  def test_says_varav_when_the_line_also_holds_days_of_its_own_period(self) -> None:
    assert late_days_suffix(["2026-10-29", "2026-10-30"], True) == ", från tidigare period: 2026-10-29 till 2026-10-30"
    assert late_days_suffix(["2026-10-30"], False) == ", varav från tidigare period: 2026-10-30"
    assert late_days_suffix([], True) == ""


def _days(kind: str, *dates: str) -> list[dict[str, Any]]:
  return [{"absence_date": day, "absence_type": kind, "hours": 8} for day in dates]


def _late(days: list[dict[str, Any]], priced: list[dict[str, Any]] | None = None) -> EmployeeAbsenceRows:
  """Late days the run reads, over sick days an earlier run priced."""
  return EmployeeAbsenceRows(period_days=days, late_days=days, lookback_sick_days=priced or [])


class TestLateAbsenceRefusal:
  def test_has_nothing_to_say_without_late_days(self) -> None:
    assert late_absence_refusal(EmployeeAbsenceRows(period_days=_days("sick", "2026-11-02")), calendar_long_leave=True) is None

  def test_refuses_late_long_leave_under_the_calendar_convention_but_not_late_vab(self) -> None:
    late = _late(_days("parental", "2026-10-29", "2026-10-30"))
    refusal = late_absence_refusal(late, calendar_long_leave=True)
    assert refusal is not None
    assert "2026-10-29 till 2026-10-30" in refusal
    assert late_absence_refusal(late, calendar_long_leave=False) is None
    assert late_absence_refusal(_late(_days("vab", "2026-10-30")), calendar_long_leave=True) is None

  def test_lets_a_late_sick_day_continue_a_sjukloneperiod_an_earlier_run_priced(self) -> None:
    rows = _late(_days("sick", "2026-10-15"), _days("sick", "2026-10-13", "2026-10-14"))
    assert late_absence_refusal(rows, calendar_long_leave=False) is None

  def test_refuses_a_late_sick_day_before_a_sick_day_an_earlier_run_priced_in_the_same_period(self) -> None:
    refusal = late_absence_refusal(_late(_days("sick", "2026-10-13"), _days("sick", "2026-10-14", "2026-10-15")), calendar_long_leave=False)
    assert refusal is not None
    assert "Sjukdagen 2026-10-13" in refusal
    assert "2026-10-14" in refusal

  def test_refuses_a_late_vab_or_parental_day_the_run_deducts_nothing_for_and_nothing_else(self) -> None:
    vab = _days("vab", "2026-10-20")
    late = [*vab, *_days("parental", "2026-10-21"), *_days("sick", "2026-10-22")]
    hourly = late_absence_refusal(_late(late), calendar_long_leave=False, no_deduction="hourly")
    assert hourly is not None
    assert "2026-10-20 till 2026-10-21" in hourly
    assert "den anställde har timlön" in hourly
    no_salary = late_absence_refusal(_late(vab), calendar_long_leave=False, no_deduction="no_salary")
    assert no_salary is not None
    assert "månadslönen är 0 kr" in no_salary
    # A late sick day is owed sjuklön even under hourly pay; timely days are no concern here.
    assert late_absence_refusal(_late(_days("sick", "2026-10-22")), calendar_long_leave=False, no_deduction="hourly") is None
    assert late_absence_refusal(EmployeeAbsenceRows(period_days=vab), calendar_long_leave=False, no_deduction="hourly") is None

  def test_a_late_sick_day_in_a_period_of_its_own_well_before_the_priced_days_is_priced_normally(self) -> None:
    assert late_absence_refusal(_late(_days("sick", "2026-10-01"), _days("sick", "2026-10-20")), calendar_long_leave=False) is None
