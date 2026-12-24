"""Port of src/lib/salary/__tests__/semesterberedning.test.ts (13 cases): the beredning math (min-20 floor, 5-year
expiry, proration, cutover pools) and the SEK reconcile + commit flow.

The TS queued Supabase answers; here the roster, ledger, opening-balance and fiscal-period rows are real, and the
adjustment is posted by the real bookkeeping engine. As in the TS, the ledger sync is mocked (it would recompute
taken_days from booked runs, of which there are none), and so are reports' trial balance and public_api's
period-lock verdict (the expected drifts and the locked case depend on those doubles). The TS mocked decryptPersonnummer; here the personnummer is stored
encrypted, and an empty one is the TS's absent personnummer (the standard rate).
"""

import json
from datetime import date
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.models.user import User
from api.public_v1 import service as public_v1
from api.reports import service as reports
from api.salary import semesterberedning
from api.salary.semesterberedning import commit_vacation_year_close, preview_vacation_year_close
from api.tests.ledger.conftest import insert_account, insert_period
from api.tests.salary.conftest import count, insert_employee, insert_row, refuse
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
  """The TS's ROSTER_ROW: sammalöneregeln, 25 days, 30 000 a month full time, employed since 2024-01-01."""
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
      employment_start=date(2024, 1, 1),
      **values,
    )
  )


async def ledger_row(session: AsyncSession, company: UUID, employee_id: str, **over: Any) -> None:
  """A closing-year (2025) employee_vacation_balances row: 25 entitled, 15 taken unless given."""
  values = {"entitled_days": 25, "accrued_days": 0, "taken_days": 15, "forced_payout_days": 0, "status": "open", **over}
  saved = json.dumps(values.pop("saved_days", {}))
  saved_taken = json.dumps(values.pop("saved_days_taken", {}))
  columns = ", ".join(values)
  await session.execute(
    text(
      f"INSERT INTO employee_vacation_balances (company_id, employee_id, vacation_year_start, saved_days, saved_days_taken, {columns}) "
      + f"VALUES (:c, :e, DATE '2025-01-01', CAST(:saved AS jsonb), CAST(:saved_taken AS jsonb), {', '.join(':' + k for k in values)})"
    ),
    {"c": company, "e": employee_id, "saved": saved, "saved_taken": saved_taken, **values},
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
