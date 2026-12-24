"""Port of src/lib/salary/__tests__/semesterberedning.test.ts (20 cases): the beredning math (min-20 floor, 5-year
expiry, proration, cutover pools) and the SEK reconcile + commit flow.

The TS queued Supabase answers; here the roster, ledger, opening-balance and fiscal-period rows are real, and the
adjustment is posted by the real bookkeeping engine. As in the TS, the ledger sync is mocked (it would recompute
taken_days from booked runs, of which there are none), and so are reports' trial balance and public_v1's
period-lock verdict (the expected drifts and the locked case depend on those doubles). The TS mocked decryptPersonnummer; here the personnummer is stored
encrypted, and an empty one is the TS's absent personnummer (the standard rate).
"""

import json
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.models.user import User
from api.money import round_ore_double
from api.public_v1 import service as public_v1
from api.reports import service as reports
from api.salary import semesterberedning
from api.salary.semesterberedning import commit_vacation_year_close, preview_vacation_year_close
from api.tests.ledger.conftest import insert_account, insert_period
from api.tests.salary.conftest import count, insert_employee, insert_line_item, insert_row, insert_run, insert_run_employee, refuse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
  """A company on the calendar vacation year, and the mocked owners: the ledger sync (always ok), the trial balance (2920 at 10 000, 2940 at 3 142) and the
  period-lock verdict (unlocked unless a test sets `lock`)."""
  state: dict[str, Any] = {"sync_calls": [], "lock": {"locked": False}}
  await session.execute(text("UPDATE company_settings SET salary_vacation_year_basis = 'calendar' WHERE company_id = :c"), {"c": company})

  async def sync(session: AsyncSession, company_id: Any, employee_ids: list[str], as_of: str | None = None) -> dict[str, Any]:
    state["sync_calls"].append((list(employee_ids), as_of))
    return {"ok": True}

  async def trial_balance(
    session: AsyncSession, company_id: Any, fiscal_period_id: str, *, closing_entry: str = "exclude", to_date: str | None = None
  ) -> dict[str, Any]:
    return {
      "rows": [
        {"account_number": "2920", "closing_credit": 10000, "closing_debit": 0},
        {"account_number": "2940", "closing_credit": 3142, "closing_debit": 0},
      ],
      "totalDebit": 0,
      "totalCredit": 0,
      "isBalanced": True,
    }

  async def period_lock(session: AsyncSession, company_id: Any, on: str) -> dict[str, Any]:
    return state["lock"]

  monkeypatch.setattr(semesterberedning, "sync_vacation_ledger_for_employees", sync)
  monkeypatch.setattr(reports, "generate_trial_balance", trial_balance)
  monkeypatch.setattr(public_v1, "check_period_lock", period_lock)
  return state


async def roster_employee(session: AsyncSession, company: UUID, user: User, *, personnummer: str | None = None, **values: Any) -> str:
  """The TS's ROSTER_ROW: sammalöneregeln, 25 days, 30 000 a month full time, employed since 2024-01-01 unless given."""
  pnr = {"personnummer": personnummer} if personnummer else {"raw_personnummer": ""}
  return str(
    await insert_employee(
      session,
      company,
      user.id,
      **pnr,
      vacation_rule="sammaloneregeln",
      vacation_days_per_year=25,
      salary_type="monthly",
      monthly_salary=30000,
      hours_per_week=40,
      workdays_per_week=5,
      **{"employment_start": date(2024, 1, 1), **values},
    )
  )


async def ledger_row(session: AsyncSession, company: UUID, employee_id: str, *, year_start: str = "2025-01-01", **over: Any) -> None:
  """A closing-year employee_vacation_balances row: 25 entitled, 15 taken unless given."""
  values = {"entitled_days": 25, "accrued_days": 0, "taken_days": 15, "forced_payout_days": 0, "status": "open", **over}
  saved = json.dumps(values.pop("saved_days", {}))
  saved_taken = json.dumps(values.pop("saved_days_taken", {}))
  columns = ", ".join(values)
  await session.execute(
    text(
      f"INSERT INTO employee_vacation_balances (company_id, employee_id, vacation_year_start, saved_days, saved_days_taken, {columns}) "
      + f"VALUES (:c, :e, :year_start, CAST(:saved AS jsonb), CAST(:saved_taken AS jsonb), {', '.join(':' + k for k in values)})"
    ),
    {"c": company, "e": employee_id, "year_start": date.fromisoformat(year_start), "saved": saved, "saved_taken": saved_taken, **values},
  )


async def period_2025(session: AsyncSession, company: UUID, user: User) -> UUID:
  return await insert_period(session, company, user.id, start=date(2025, 1, 1), end=date(2025, 12, 31))


async def anna(session: AsyncSession, company: UUID, user: User, **ledger: Any) -> str:
  """Anna, her closing-year ledger row and the 2025 fiscal period: the TS's queuePreview."""
  employee_id = await roster_employee(session, company, user)
  await ledger_row(session, company, employee_id, **ledger)
  await period_2025(session, company, user)
  return employee_id


class TestPreviewBeredningMath:
  async def test_rolls_only_days_above_the_20_day_floor_and_flags_the_rest(
    self, session: AsyncSession, user: User, company: UUID, world: dict[str, Any]
  ) -> None:
    await anna(session, company, user)

    result = await preview_vacation_year_close(session, company, "2025-01-01")
    assert result["ok"] is True, result
    row = result["data"]["rows"][0]
    # remaining 10, but only entitled - 20 = 5 are saveable.
    assert row["remaining_days"] == 10
    assert row["saveable_days"] == 5
    assert row["untaken_below_floor_days"] == 5
    assert row["saved_days_after"] == {"2025": 5}
    assert row["next_year_entitled"] == 25

  async def test_expires_saved_days_older_than_5_years_into_forced_payout(
    self, session: AsyncSession, user: User, company: UUID, world: dict[str, Any]
  ) -> None:
    # 2020 was saveable through 2025: expires at THIS close.
    await anna(session, company, user, taken_days=25, saved_days={"2020": 3, "2022": 2})

    result = await preview_vacation_year_close(session, company, "2025-01-01")
    assert result["ok"] is True, result
    row = result["data"]["rows"][0]
    assert row["expiring_days"] == 3
    assert row["saved_days_after"] == {"2022": 2}

  async def test_computes_the_sek_drift_against_the_booked_2920_2940(self, session: AsyncSession, user: User, company: UUID, world: dict[str, Any]) -> None:
    await anna(session, company, user, saved_days={"2023": 2})

    result = await preview_vacation_year_close(session, company, "2025-01-01")
    assert result["ok"] is True, result
    sek, rows = result["data"]["sek"], result["data"]["rows"]
    # Day value sammalöneregeln: 30000/21 + 30000 x 0.0043 = 1428.57 + 129 = 1557.57.
    assert rows[0]["day_value_sek"] == 1557.57
    # Liability days = remaining 10 + saved 2 = 12.
    assert rows[0]["computed_liability_sek"] == 18690.84
    assert sek["computed_liability"] == 18690.84
    assert sek["booked_2920"] == 10000
    assert sek["drift_2920"] == 8690.84
    assert sek["adjustment_needed"] is True

  async def test_applies_per_employee_age_tier_avgifter_to_the_2940_target(
    self, session: AsyncSession, user: User, company: UUID, world: dict[str, Any]
  ) -> None:
    born_1990 = await roster_employee(session, company, user, personnummer="199006151234")
    born_1957 = await roster_employee(session, company, user, personnummer="195706151234", first_name="Sven")
    born_1935 = await roster_employee(session, company, user, personnummer="193506151234", first_name="Ulla")
    for employee_id in (born_1990, born_1957, born_1935):
      await ledger_row(session, company, employee_id)
    await period_2025(session, company, user)

    result = await preview_vacation_year_close(session, company, "2025-01-01")
    assert result["ok"] is True, result
    rows, sek = result["data"]["rows"], result["data"]["sek"]

    # Settlement year 2026: born 1990 standard, born 1957 fyllt 67 vid årets ingång (10.21%), born 1935 exempt (0%).
    rates = {r["employee_id"]: r["avgifter_rate"] for r in rows}
    assert [rates[born_1990], rates[born_1957], rates[born_1935]] == [0.3142, 0.1021, 0]
    # Each employee: 10 remaining days x 1557.57 = 15 575.70 liability.
    # 15575.70 x 0.3142 = 4893.88, 15575.70 x 0.1021 = 1590.28, exempt 0.
    assert sek["computed_avgifter"] == 6484.16
    assert sek["drift_2940"] == 3342.16

  async def test_refuses_to_close_a_year_that_has_not_ended(self, session: AsyncSession, company: UUID, world: dict[str, Any]) -> None:
    current_year = date.today().year
    result = await preview_vacation_year_close(session, company, f"{current_year}-01-01")
    assert result["ok"] is False
    assert result["code"] == "VACATION_YEAR_NOT_ENDED"

  async def test_refuses_to_preview_an_already_closed_year(self, session: AsyncSession, user: User, company: UUID, world: dict[str, Any]) -> None:
    await anna(session, company, user)
    await insert_row(session, "vacation_year_closures", {"company_id": company, "vacation_year_start": date(2025, 1, 1), "report": "{}"})

    result = await preview_vacation_year_close(session, company, "2025-01-01")
    assert result["ok"] is False
    assert result["code"] == "VACATION_YEAR_ALREADY_CLOSED"


class TestCommitVacationYearClose:
  async def test_closes_the_year_rolls_balances_and_books_the_drift_adjustment(
    self, session: AsyncSession, user: User, company: UUID, world: dict[str, Any]
  ) -> None:
    employee_id = await anna(session, company, user)
    for number in ("2920", "2940", "7290", "7519"):
      await insert_account(session, company, user.id, number)

    result = await commit_vacation_year_close(session, company, user.id, "2025-01-01", book_adjustment=True)

    assert result["ok"] is True, result
    closure_id, entry_id = result["data"]["closure_id"], result["data"]["adjustment_entry_id"]
    closure = (
      (await session.execute(text("SELECT adjustment_entry_id, report FROM vacation_year_closures WHERE id = :id"), {"id": closure_id})).mappings().one()
    )
    assert str(closure["adjustment_entry_id"]) == entry_id
    assert closure["report"]["sek"]["drift_2920"] == result["data"]["report"]["sek"]["drift_2920"]

    # The adjustment entry goes through the bookkeeping engine with balanced 7290/2920 + 7519/2940 legs.
    entry = (
      (await session.execute(text("SELECT entry_date, source_type, source_id, status FROM journal_entries WHERE id = :id"), {"id": entry_id})).mappings().one()
    )
    assert entry["entry_date"] == date(2025, 12, 31)
    assert entry["source_type"] == "salary_payment"
    assert str(entry["source_id"]) == closure_id
    assert entry["status"] == "posted"
    lines = (
      (
        await session.execute(
          text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :id"), {"id": entry_id}
        )
      )
      .mappings()
      .all()
    )
    assert sum(line["debit_amount"] for line in lines) == sum(line["credit_amount"] for line in lines)
    assert sorted(line["account_number"] for line in lines) == ["2920", "2940", "7290", "7519"]

    # The closing year is closed and the next year carries the rolled days.
    balances = {
      str(r["vacation_year_start"]): r
      for r in (
        await session.execute(
          text("SELECT vacation_year_start, status, entitled_days, saved_days FROM employee_vacation_balances WHERE employee_id = :e"), {"e": employee_id}
        )
      ).mappings()
    }
    assert balances["2025-01-01"]["status"] == "closed"
    assert (balances["2026-01-01"]["status"], balances["2026-01-01"]["entitled_days"], balances["2026-01-01"]["saved_days"]) == ("open", 25, {"2025": 5})

  async def test_splits_the_2920_drift_over_7090_and_7290_by_liability(self, session: AsyncSession, user: User, company: UUID, world: dict[str, Any]) -> None:
    # The drift's cost side splits per category, pro rata by each employee's liability (7090 arbetare, 7290 everyone
    # else); 2920 stays one line.
    tjansteman = await roster_employee(session, company, user, employment_type="employee", personnel_category="tjansteman")
    arbetare = await roster_employee(session, company, user, personnummer="199006151234", employment_type="employee", personnel_category="arbetare")
    for employee_id in (tjansteman, arbetare):
      await ledger_row(session, company, employee_id)
    await period_2025(session, company, user)
    for number in ("2920", "2940", "7090", "7290", "7519"):
      await insert_account(session, company, user.id, number)

    result = await commit_vacation_year_close(session, company, user.id, "2025-01-01", book_adjustment=True)

    assert result["ok"] is True, result
    accounts = {r["employee_id"]: r["liability_change_account"] for r in result["data"]["report"]["rows"]}
    assert accounts == {tjansteman: "7290", arbetare: "7090"}
    lines = (
      await session.execute(
        text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :id"),
        {"id": result["data"]["adjustment_entry_id"]},
      )
    ).all()
    [credit_2920] = [credit for account, _, credit in lines if account == "2920"]
    assert credit_2920 > 0
    [debit_7090] = [debit for account, debit, _ in lines if account == "7090"]
    [debit_7290] = [debit for account, debit, _ in lines if account == "7290"]
    # Equal liabilities: equal halves, and the parts sum to the 2920 leg.
    assert abs(debit_7090 - debit_7290) <= Decimal("0.01")
    assert debit_7090 + debit_7290 == credit_2920

  async def test_fails_cleanly_when_the_adjustment_period_is_locked_before_any_writes(
    self, session: AsyncSession, user: User, company: UUID, world: dict[str, Any]
  ) -> None:
    await anna(session, company, user)
    world["lock"] = {"locked": True, "reason": "period_closed"}

    result = await commit_vacation_year_close(session, company, user.id, "2025-01-01", book_adjustment=True)

    assert result["ok"] is False
    assert result["code"] == "PERIOD_LOCKED"
    assert await count(session, "SELECT count(*) FROM journal_entries WHERE company_id = :c", c=company) == 0
    assert await count(session, "SELECT count(*) FROM vacation_year_closures WHERE company_id = :c", c=company) == 0

  async def test_maps_a_closure_insert_conflict_to_vacation_year_already_closed(
    self, session: AsyncSession, user: User, company: UUID, world: dict[str, Any]
  ) -> None:
    await anna(session, company, user, taken_days=25)
    # The closure insert races another close that the preview's replay check did not see yet.
    await refuse(session, "vacation_year_closures", when="BEFORE INSERT", message="duplicate", errcode="23505")

    result = await commit_vacation_year_close(session, company, user.id, "2025-01-01", book_adjustment=False)

    assert result["ok"] is False
    assert result["code"] == "VACATION_YEAR_ALREADY_CLOSED"


class TestPreviewCategorizedCutoverPools:
  async def test_lapses_unpaid_days_and_lets_forskott_days_taken_reduce_next_years_entitlement(
    self, session: AsyncSession, user: User, company: UUID, world: dict[str, Any]
  ) -> None:
    # Cutover pool granted 3 förskott days; the ledger still holds 1, so 2 were taken.
    employee_id = await anna(session, company, user, taken_days=25, unpaid_days=4, advance_days=1)
    await insert_row(
      session,
      "employee_opening_balances",
      {"company_id": company, "employee_id": UUID(employee_id), "cutover_date": date(2025, 9, 1), "vacation_advance_days_remaining": 3},
    )

    result = await preview_vacation_year_close(session, company, "2025-01-01")
    assert result["ok"] is True, result
    row = result["data"]["rows"][0]
    assert row["unpaid_days_lapsed"] == 4
    assert row["advance_days_taken"] == 2
    # The pools the close nets out must be in the projection, or they read as missing and the close silently reports
    # zero consumption.
    for column in ("unpaid_days", "advance_days", "saved_days_taken"):
      assert column in semesterberedning._LEDGER_COLUMNS
    assert row["next_year_entitled"] == 23

  async def test_ignores_the_forskott_pool_of_a_cutover_outside_the_closing_year(
    self, session: AsyncSession, user: User, company: UUID, world: dict[str, Any]
  ) -> None:
    employee_id = await anna(session, company, user, taken_days=25, advance_days=0)
    await insert_row(
      session,
      "employee_opening_balances",
      {"company_id": company, "employee_id": UUID(employee_id), "cutover_date": date(2024, 9, 1), "vacation_advance_days_remaining": 3},
    )

    result = await preview_vacation_year_close(session, company, "2025-01-01")
    assert result["ok"] is True, result
    assert result["data"]["rows"][0]["advance_days_taken"] == 0
    assert result["data"]["rows"][0]["next_year_entitled"] == 25

  async def test_rolls_only_the_sparade_dagar_still_held_after_saved_category_consumption(
    self, session: AsyncSession, user: User, company: UUID, world: dict[str, Any]
  ) -> None:
    await anna(session, company, user, taken_days=25, saved_days={"2023": 2, "2024": 3}, saved_days_taken={"2023": 2, "2024": 1})

    result = await preview_vacation_year_close(session, company, "2025-01-01")
    assert result["ok"] is True, result
    row = result["data"]["rows"][0]
    assert row["saved_days_before"] == {"2023": 0, "2024": 2}
    assert row["saved_days_after"] == {"2024": 2}
    # Liability covers the 2 saved days still held, nothing for the consumed ones.
    assert row["computed_liability_sek"] == 2 * row["day_value_sek"]

  async def test_reads_the_legacy_ledger_row_unchanged(self, session: AsyncSession, user: User, company: UUID, world: dict[str, Any]) -> None:
    await anna(session, company, user, taken_days=25, saved_days={"2024": 3})

    result = await preview_vacation_year_close(session, company, "2025-01-01")
    assert result["ok"] is True, result
    row = result["data"]["rows"][0]
    assert row["saved_days_before"] == {"2024": 3}
    assert row["unpaid_days_lapsed"] == 0
    assert row["advance_days_taken"] == 0
    assert row["next_year_entitled"] == 25


class TestPreviewVariablePayUnderSammaloneregeln:
  """Rörliga lönedelar (Semesterlagen 16 a §): real payslips of the closing year and the year before."""

  SAMMALONE = "Semesteravsättning (sammalöneregeln, tillägg 0,43 %)"
  PROCENT = "Semesteravsättning (procentregeln 12 %)"

  async def _payslip(
    self, session: AsyncSession, company: UUID, user: User, employee_id: str, month: str, line: dict[str, Any], *, status: str = "booked", rule: str = SAMMALONE
  ) -> None:
    year, month_number = (int(part) for part in month.split("-"))
    run_id = await insert_run(session, company, user.id, period_year=year, period_month=month_number, status=status)
    breakdown = json.dumps({"steps": [{"label": rule}]})
    payslip = await insert_run_employee(session, company, run_id, UUID(employee_id), calculation_breakdown=breakdown)
    await insert_line_item(session, company, payslip, **line)

  @staticmethod
  def _ob(amount: float) -> dict[str, Any]:
    return {"item_type": "ob_weekend", "amount": amount, "is_taxable": True, "is_vacation_basis": True}

  @staticmethod
  def _payout(amount: float) -> dict[str, Any]:
    return {
      "item_type": "semesterersattning",
      "amount": amount,
      "is_taxable": True,
      "is_vacation_basis": False,
      "calculation_source": "vacation_compensation",
    }

  @staticmethod
  async def _row(session: AsyncSession, company: UUID) -> dict[str, Any]:
    result = await preview_vacation_year_close(session, company, "2025-01-01")
    assert result["ok"] is True, result
    return result["data"]["rows"][0]

  async def test_adds_12_percent_of_the_closing_year_variable_pay_to_the_liability(
    self, session: AsyncSession, user: User, company: UUID, world: dict[str, Any]
  ) -> None:
    employee_id = await anna(session, company, user)
    without = await self._row(session, company)
    await self._payslip(session, company, user, employee_id, "2025-03", self._ob(5000))
    await self._payslip(session, company, user, employee_id, "2025-06", self._ob(2500))

    row = await self._row(session, company)
    assert without["variable_vacation_pay_sek"] == 0
    assert row["variable_vacation_pay_sek"] == 900
    assert row["computed_liability_sek"] == round_ore_double(without["computed_liability_sek"] + 900)

  async def test_leaves_out_the_previous_year_once_paid_and_runs_under_procentregeln_or_not_yet_approved(
    self, session: AsyncSession, user: User, company: UUID, world: dict[str, Any]
  ) -> None:
    employee_id = await anna(session, company, user)
    # 2024 variable pay, paid out in the first 2025 run.
    await self._payslip(session, company, user, employee_id, "2024-11", self._ob(3000))
    await self._payslip(session, company, user, employee_id, "2025-01", self._payout(360))
    # Calculated under procentregeln: its 12 % base already has the OB.
    await self._payslip(session, company, user, employee_id, "2025-02", self._ob(4000), rule=self.PROCENT)
    # A draft is not pay that has fallen due.
    await self._payslip(session, company, user, employee_id, "2025-12", self._ob(1000), status="draft")
    await self._payslip(session, company, user, employee_id, "2025-05", self._ob(5000))

    assert (await self._row(session, company))["variable_vacation_pay_sek"] == 600

  async def test_carries_a_previous_year_variable_part_nobody_paid(self, session: AsyncSession, user: User, company: UUID, world: dict[str, Any]) -> None:
    employee_id = await anna(session, company, user)
    await self._payslip(session, company, user, employee_id, "2024-11", self._ob(3000))

    assert (await self._row(session, company))["variable_vacation_pay_sek"] == 360


async def statutory_year_2025(session: AsyncSession, company: UUID, user: User) -> None:
  """The statutory April to March basis, and the fiscal period covering the closing day 2026-03-31."""
  await session.execute(text("UPDATE company_settings SET salary_vacation_year_basis = 'statutory_apr_mar' WHERE company_id = :c"), {"c": company})
  await insert_period(session, company, user.id, start=date(2026, 1, 1), end=date(2026, 12, 31))


class TestPreviewTheStatutoryBasisOwesNextYearsDaysToo:
  async def test_values_the_untaken_days_plus_the_days_earned_in_the_closing_intjanandear(
    self, session: AsyncSession, user: User, company: UUID, world: dict[str, Any]
  ) -> None:
    # Semesterlagen 7 §.
    await statutory_year_2025(session, company, user)
    employee_id = await roster_employee(session, company, user)
    await ledger_row(session, company, employee_id, year_start="2025-04-01", accrued_days=25, taken_days=20)

    result = await preview_vacation_year_close(session, company, "2025-04-01")
    assert result["ok"] is True, result
    row = result["data"]["rows"][0]
    assert row["remaining_days"] == 5
    # April 2025 to March 2026, employed throughout: the next semesterår's 25 days.
    assert row["earning_days"] == 25
    day_value = round_ore_double(30000 / 21 + 30000 * 0.0043)
    assert row["day_value_sek"] == day_value
    assert row["computed_liability_sek"] == round_ore_double(30 * day_value)


class TestPreviewNextYearsPaidDaysFollowSemesterlagen7:
  async def test_statutory_basis_a_hire_during_the_closing_intjanandear_gets_the_days_it_earned(
    self, session: AsyncSession, user: User, company: UUID, world: dict[str, Any]
  ) -> None:
    await statutory_year_2025(session, company, user)
    employee_id = await roster_employee(session, company, user, employment_start=date(2025, 10, 1))
    await ledger_row(session, company, employee_id, year_start="2025-04-01", entitled_days=0, taken_days=0)

    result = await preview_vacation_year_close(session, company, "2025-04-01")
    assert result["ok"] is True, result
    row = result["data"]["rows"][0]
    # 182 of the intjänandeår's 365 days employed: 12.47, rounded up. The close used to count the new semesterår's days
    # instead and wrote 25, beside the 13 earning days it valued.
    assert row["earning_days"] == 13
    assert row["next_year_entitled"] == 13

  async def test_calendar_basis_an_employment_ending_in_the_new_year_pro_rates(
    self, session: AsyncSession, user: User, company: UUID, world: dict[str, Any]
  ) -> None:
    # The new year is its own intjänandeår.
    employee_id = await roster_employee(session, company, user, employment_end=date(2026, 6, 30))
    await ledger_row(session, company, employee_id, taken_days=25)
    await period_2025(session, company, user)

    result = await preview_vacation_year_close(session, company, "2025-01-01")
    assert result["ok"] is True, result
    # Employed 181 of 2026's 365 days: 12.40, rounded up.
    assert result["data"]["rows"][0]["next_year_entitled"] == 13
