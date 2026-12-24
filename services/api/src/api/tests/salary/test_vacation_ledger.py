"""Port of src/lib/salary/__tests__/vacation-ledger.test.ts (28 cases): vacation-year boundaries, the ledger sync
and the paid days of a semesterår.

The TS queued the company_settings basis, the employee, the opening balances, the open ledger rows and the booked
run rows, and captured the upsert payload. Here they are rows in the migrated database and the payload is what the
sync left in employee_vacation_balances (every open row of the employee is in the upsert, so the employee's rows
are the payload). The "never throws" case renames employees (the TS's queued read error).
"""

import json
from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.salary.vacation_ledger import compute_entitled_days, paid_days_earned_in, sync_vacation_ledger_for_employees
from api.salary.vacation_year import get_closable_year_start, get_vacation_year_bounds, get_vacation_year_start
from api.tests.salary.conftest import insert_employee, insert_line_item, insert_run, insert_run_employee, rename_table
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_LEDGER_COLUMNS = (
  "vacation_year_start, entitled_days, accrued_days, taken_days, saved_days, forced_payout_days, status, unpaid_days, advance_days, saved_days_taken"
)


class TestVacationYearHelpers:
  def test_calendar_basis_jan_1_boundary(self) -> None:
    assert get_vacation_year_start("2026-07-13", "calendar") == "2026-01-01"
    assert get_vacation_year_start("2026-01-01", "calendar") == "2026-01-01"
    assert get_vacation_year_bounds("2026-01-01") == {"start": "2026-01-01", "end": "2027-01-01"}
    assert get_closable_year_start("2026-07-13", "calendar") == "2025-01-01"

  def test_statutory_basis_apr_1_boundary_jan_mar_belongs_to_the_previous_start(self) -> None:
    assert get_vacation_year_start("2026-07-13", "statutory_apr_mar") == "2026-04-01"
    assert get_vacation_year_start("2026-03-31", "statutory_apr_mar") == "2025-04-01"
    assert get_vacation_year_start("2026-04-01", "statutory_apr_mar") == "2026-04-01"
    assert get_vacation_year_bounds("2025-04-01") == {"start": "2025-04-01", "end": "2026-04-01"}
    assert get_closable_year_start("2026-02-15", "statutory_apr_mar") == "2024-04-01"


def vacation_line(quantity: float, category: str | None = None, saved_year: str | None = None) -> dict[str, Any]:
  return {"quantity": quantity, "vacation_category": category, "vacation_saved_year": saved_year}


def booked(
  month: int,
  days: float,
  lines: list[dict[str, Any]] | None = None,
  window: tuple[str, str] | None = None,
  year: int = 2026,
  **sre: Any,
) -> dict[str, Any]:
  """A booked run of the month with the employee on it; `sre` sets more of the run employee's columns."""
  return {"year": year, "month": month, "days": days, "lines": lines or [], "window": window, "sre": sre}


CATEGORIZED_OPENING: dict[str, Any] = {
  "cutover_date": "2026-09-01",
  "vacation_paid_days_remaining": 10,
  "vacation_days_taken_this_year": 8,
  "vacation_saved_days_by_year": {"2024": 2, "2025": 5},
  "vacation_as_of_date": None,
  "vacation_unpaid_days_remaining": 5,
  "vacation_advance_days_remaining": 3,
  "vacation_extra_paid_days_remaining": 2,
}


class Ledger:
  """queueBase: the company's basis, the employee, the opening row, open ledger rows and booked runs as rows."""

  def __init__(self, session: AsyncSession, user: User, company: UUID) -> None:
    self.session, self.user, self.company = session, user, company
    self.employee_id: UUID | None = None

  async def seed(
    self,
    *,
    basis: str = "calendar",
    employment_start: str = "2015-01-01",
    saved_legacy: float = 0,
    opening: dict[str, Any] | None = None,
    open_rows: list[dict[str, Any]] | None = None,
    runs: list[dict[str, Any]] | None = None,
  ) -> None:
    await self.session.execute(text("UPDATE company_settings SET salary_vacation_year_basis = :b WHERE company_id = :c"), {"b": basis, "c": self.company})
    # Long-tenured by default so the pro-rating cases stay opt-in.
    self.employee_id = await insert_employee(
      self.session,
      self.company,
      self.user.id,
      vacation_days_per_year=25,
      vacation_days_saved=saved_legacy,
      vacation_rule="procentregeln",
      employment_start=date.fromisoformat(employment_start),
    )
    if opening is not None:
      await self.opening(opening)
    for open_row in open_rows or []:
      await self.open_row(open_row)
    for run in runs or []:
      await self.booked_run(run)

  async def opening(self, opening: dict[str, Any]) -> None:
    values = {
      **opening,
      "cutover_date": date.fromisoformat(opening["cutover_date"]),
      "vacation_saved_days_by_year": json.dumps(opening.get("vacation_saved_days_by_year") or {}),
    }
    if opening.get("vacation_as_of_date"):
      values["vacation_as_of_date"] = date.fromisoformat(opening["vacation_as_of_date"])
    columns = ", ".join(values)
    placeholders = ", ".join(f"CAST(:{k} AS jsonb)" if k == "vacation_saved_days_by_year" else f":{k}" for k in values)
    await self.session.execute(
      text(f"INSERT INTO employee_opening_balances (company_id, employee_id, {columns}) VALUES (:company_id, :employee_id, {placeholders})"),
      {"company_id": self.company, "employee_id": self.employee_id, **values},
    )

  async def open_row(self, open_row: dict[str, Any]) -> None:
    await self.session.execute(
      text(
        "INSERT INTO employee_vacation_balances (company_id, employee_id, vacation_year_start, entitled_days, accrued_days, taken_days, saved_days, "
        + "forced_payout_days, status) VALUES (:c, :e, :y, :entitled, :accrued, :taken, CAST(:saved AS jsonb), :forced, 'open')"
      ),
      {
        "c": self.company,
        "e": self.employee_id,
        "y": date.fromisoformat(open_row["vacation_year_start"]),
        "entitled": open_row["entitled_days"],
        "accrued": open_row["accrued_days"],
        "taken": open_row["taken_days"],
        "saved": json.dumps(open_row["saved_days"]),
        "forced": open_row["forced_payout_days"],
      },
    )

  async def booked_run(self, run: dict[str, Any]) -> None:
    window: dict[str, Any] = {}
    if run["window"] is not None:
      window = {"deviation_period_start": date.fromisoformat(run["window"][0]), "deviation_period_end": date.fromisoformat(run["window"][1])}
    run_id = await insert_run(self.session, self.company, self.user.id, period_year=run["year"], period_month=run["month"], status="booked", **window)
    assert self.employee_id is not None
    sre = await insert_run_employee(self.session, self.company, run_id, self.employee_id, vacation_days_taken=run["days"], **run["sre"])
    for line in run["lines"]:
      await insert_line_item(self.session, self.company, sre, item_type="vacation", description="Semester", amount=0, **line)

  async def sync(self, as_of: str) -> dict[str, Any]:
    return await sync_vacation_ledger_for_employees(self.session, self.company, [str(self.employee_id)], as_of)

  async def rows(self) -> list[dict[str, Any]]:
    """The employee's ledger rows (the sync's upsert payload), oldest year first."""
    result = await self.session.execute(
      text(f"SELECT {_LEDGER_COLUMNS} FROM employee_vacation_balances WHERE employee_id = :e ORDER BY vacation_year_start"), {"e": self.employee_id}
    )
    return [{**dict(r), "vacation_year_start": r["vacation_year_start"].isoformat()} for r in result.mappings()]


@pytest.fixture
def ledger(session: AsyncSession, user: User, company: UUID) -> Ledger:
  return Ledger(session, user, company)


@pytest.mark.asyncio
class TestSyncVacationLedgerForEmployees:
  async def test_lazy_seeds_the_current_year_and_recomputes_taken_from_booked_runs(self, ledger: Ledger) -> None:
    # The 2025 run is outside the current vacation year's bounds.
    await ledger.seed(runs=[booked(6, 3), booked(7, 2), booked(7, 5, year=2025)])
    result = await ledger.sync("2026-07-13")
    assert result["ok"] is True
    rows = await ledger.rows()
    assert len(rows) == 1
    assert rows[0]["vacation_year_start"] == "2026-01-01"
    assert rows[0]["entitled_days"] == 25
    assert rows[0]["taken_days"] == 5
    # Calendar basis: sammanfallande year, accrued stays 0.
    assert rows[0]["accrued_days"] == 0

  async def test_pro_rates_entitled_days_for_a_mid_intjanandear_hire(self, ledger: Ledger) -> None:
    # Hired 2025-05-19: of the intjänandeår 2025-04-01..2026-04-01 (365 days), 317 employed: 317/365 x 25 = 21.71,
    # rounded UP to 22 (Semesterlagen 7 §).
    await ledger.seed(basis="statutory_apr_mar", employment_start="2025-05-19")
    assert (await ledger.sync("2026-07-13"))["ok"] is True
    row = (await ledger.rows())[0]
    assert row["vacation_year_start"] == "2026-04-01"
    assert row["entitled_days"] == 22

  async def test_gives_a_full_entitlement_to_someone_employed_the_whole_intjanandear(self, ledger: Ledger) -> None:
    await ledger.seed(basis="statutory_apr_mar", employment_start="2015-01-01")
    assert (await ledger.sync("2026-07-13"))["ok"] is True
    assert (await ledger.rows())[0]["entitled_days"] == 25

  async def test_accrues_from_the_employment_date_not_the_vacation_year_boundary(self, ledger: Ledger) -> None:
    # Hired 2026-07-01, three whole months into the year starting 2026-04-01 as of 2026-10-15: 3/12 x 25 = 6.25,
    # held to half days = 6.5. Counting from the year boundary would credit 12.5.
    await ledger.seed(basis="statutory_apr_mar", employment_start="2026-07-01")
    assert (await ledger.sync("2026-10-15"))["ok"] is True
    assert (await ledger.rows())[0]["accrued_days"] == 6.5

  async def test_counts_a_short_weeks_days_off_as_paid_days_at_each_payslips_factor(self, ledger: Ledger) -> None:
    # Four days a week: 20 days off use the year's 25 paid days, so nothing is left to save or pay out at the close.
    await ledger.seed(runs=[booked(6, 15, vacation_paid_days_per_day_off=1.25), booked(7, 5, vacation_paid_days_per_day_off=1.25)])
    assert (await ledger.sync("2026-07-13"))["ok"] is True
    row = (await ledger.rows())[0]
    assert (row["entitled_days"], row["taken_days"]) == (25, 25)

  async def test_pro_rates_entitled_days_for_a_hire_during_a_sammanfallande_calendar_year(self, ledger: Ledger) -> None:
    # Hired 2026-05-19: 227 of 365 days employed, 227/365 x 25 = 15.55, rounded UP to 16 (Semesterlagen 7 §).
    await ledger.seed(basis="calendar", employment_start="2026-05-19")
    assert (await ledger.sync("2026-07-13"))["ok"] is True
    row = (await ledger.rows())[0]
    # Earning and taking share the year: nothing accrues toward another one.
    assert (row["entitled_days"], row["accrued_days"]) == (16, 0)

  async def test_a_hire_on_1_june_earns_15_paid_days_of_the_calendar_year(self, ledger: Ledger) -> None:
    await ledger.seed(basis="calendar", employment_start="2026-06-01")
    assert (await ledger.sync("2026-12-31"))["ok"] is True
    row = (await ledger.rows())[0]
    assert (row["vacation_year_start"], row["entitled_days"]) == ("2026-01-01", 15)

  async def test_seeds_entitled_and_saved_days_from_the_cutover_opening_row(self, ledger: Ledger) -> None:
    await ledger.seed(opening={"cutover_date": "2026-07-01", "vacation_paid_days_remaining": 12.5, "vacation_saved_days_by_year": {"2025": 5}})
    assert (await ledger.sync("2026-07-13"))["ok"] is True
    row = (await ledger.rows())[0]
    assert row["entitled_days"] == 12.5
    assert row["saved_days"] == {"2025": 5}

  async def test_seeds_cutover_year_entitled_and_taken_including_pre_cutover_taken_days(self, ledger: Ledger) -> None:
    await ledger.seed(
      opening={"cutover_date": "2026-07-01", "vacation_paid_days_remaining": 12.5, "vacation_days_taken_this_year": 7, "vacation_saved_days_by_year": {}},
      runs=[booked(7, 2)],
    )
    assert (await ledger.sync("2026-07-13"))["ok"] is True
    row = (await ledger.rows())[0]
    # entitled = remaining + pre-cutover taken; taken = booked + pre-cutover. Remaining stays 12.5 - 2 = 10.5.
    assert row["entitled_days"] == 19.5
    assert row["taken_days"] == 9

  async def test_seeds_legacy_vacation_days_saved_under_the_previous_year_when_no_cutover_row_exists(self, ledger: Ledger) -> None:
    await ledger.seed(saved_legacy=4)
    assert (await ledger.sync("2026-07-13"))["ok"] is True
    assert (await ledger.rows())[0]["saved_days"] == {"2025": 4}

  async def test_recomputes_existing_open_rows_instead_of_duplicating_them(self, ledger: Ledger) -> None:
    await ledger.seed(
      open_rows=[
        # taken_days stale: the recompute must overwrite it from the booked runs.
        {"vacation_year_start": "2026-01-01", "entitled_days": 25, "accrued_days": 0, "taken_days": 99, "saved_days": {"2025": 2}, "forced_payout_days": 0}
      ],
      runs=[booked(5, 1)],
    )
    assert (await ledger.sync("2026-07-13"))["ok"] is True
    rows = await ledger.rows()
    assert len(rows) == 1
    assert rows[0]["taken_days"] == 1
    assert rows[0]["saved_days"] == {"2025": 2}

  async def test_re_derives_a_stale_entitled_days_on_existing_rows(self, ledger: Ledger) -> None:
    # Same mid-intjänandeår hire as the seed case (22); the stored row still says the flat 25.
    await ledger.seed(
      basis="statutory_apr_mar",
      employment_start="2025-05-19",
      open_rows=[{"vacation_year_start": "2026-04-01", "entitled_days": 25, "accrued_days": 0, "taken_days": 0, "saved_days": {}, "forced_payout_days": 0}],
    )
    assert (await ledger.sync("2026-07-13"))["ok"] is True
    rows = await ledger.rows()
    assert len(rows) == 1
    assert rows[0]["entitled_days"] == 22

  async def test_recompute_keeps_the_opening_derived_values_on_the_cutover_year_row(self, ledger: Ledger) -> None:
    # The opening balance outranks recomputation for the year containing cutover_date, and its pre-cutover taken
    # days must survive every sync, not just the first seed.
    await ledger.seed(
      opening={"cutover_date": "2026-07-01", "vacation_paid_days_remaining": 10, "vacation_days_taken_this_year": 8, "vacation_saved_days_by_year": {}},
      # A stale pre-fix seed: remaining only.
      open_rows=[{"vacation_year_start": "2026-01-01", "entitled_days": 10, "accrued_days": 0, "taken_days": 0, "saved_days": {}, "forced_payout_days": 0}],
      runs=[booked(7, 2)],
    )
    assert (await ledger.sync("2026-07-13"))["ok"] is True
    rows = await ledger.rows()
    assert len(rows) == 1
    assert rows[0]["entitled_days"] == 18
    assert rows[0]["taken_days"] == 10

  async def test_accrues_toward_next_year_on_the_statutory_basis(self, ledger: Ledger) -> None:
    await ledger.seed(basis="statutory_apr_mar")
    assert (await ledger.sync("2026-10-15"))["ok"] is True
    row = (await ledger.rows())[0]
    assert row["vacation_year_start"] == "2026-04-01"
    # Apr -> Oct = 6 whole months: 6/12 x 25 = 12.5.
    assert row["accrued_days"] == 12.5

  async def test_never_throws_db_errors_return_ok_false(self, session: AsyncSession, company: UUID) -> None:
    await rename_table(session, "employees")
    result = await sync_vacation_ledger_for_employees(session, company, ["bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"], "2026-07-13")
    assert result["ok"] is False


@pytest.mark.asyncio
class TestSyncPast1000BookedPayslips:
  async def test_counts_the_vacation_days_of_every_booked_payslip_not_the_first_1000(self, ledger: Ledger) -> None:
    await ledger.seed()
    run = await insert_run(ledger.session, ledger.company, ledger.user.id, period_month=6, status="booked")
    params = {"c": ledger.company, "e": ledger.employee_id, "r": run}
    # A period holds one booked run, so the other 1,000 payslips are in later years, outside the ledger year.
    await ledger.session.execute(
      text(
        "INSERT INTO salary_runs (id, company_id, user_id, period_year, period_month, payment_date, status, voucher_series) "
        + "SELECT gen_random_uuid(), company_id, user_id, 2100 + n / 12, n % 12 + 1, payment_date, status, voucher_series "
        + "FROM salary_runs, generate_series(1, 1000) AS n WHERE id = :r AND company_id = :c"
      ),
      {"c": ledger.company, "r": run},
    )
    payslips = (
      "INSERT INTO salary_run_employees (id, salary_run_id, employee_id, company_id, employment_degree, monthly_salary, salary_type, vacation_days_taken) "
      + "SELECT {id}, r.id, :e, :c, 100, 30000, 'monthly', {days} FROM salary_runs r WHERE r.company_id = :c AND {where}"
    )
    await ledger.session.execute(text(payslips.format(id="gen_random_uuid()", days=0, where="r.id <> :r")), params)
    # The payslip with the days sorts last, past the first 1,000.
    await ledger.session.execute(text(payslips.format(id="'ffffffff-ffff-4fff-bfff-ffffffffffff'", days=3, where="r.id = :r")), params)
    count = await ledger.session.scalar(text("SELECT count(*) FROM salary_run_employees WHERE employee_id = :e"), {"e": ledger.employee_id})
    assert count == 1001

    assert (await ledger.sync("2026-07-13"))["ok"] is True
    assert (await ledger.rows())[0]["taken_days"] == 3


@pytest.mark.asyncio
class TestCategorizedVacationLines:
  async def test_seeds_the_pools_from_the_cutover_row_and_folds_extra_paid_days_into_entitled(self, ledger: Ledger) -> None:
    await ledger.seed(opening=CATEGORIZED_OPENING)
    assert (await ledger.sync("2026-09-13"))["ok"] is True
    row = (await ledger.rows())[0]
    # paid 10 + extra paid 2 + already taken 8
    assert row["entitled_days"] == 20
    assert row["taken_days"] == 8
    assert row["unpaid_days"] == 5
    assert row["advance_days"] == 3
    assert row["saved_days"] == {"2024": 2, "2025": 5}
    assert row["saved_days_taken"] == {}

  async def test_splits_a_booked_run_by_category_paid_share_own_pools_oldest_saved_year_first(self, ledger: Ledger) -> None:
    await ledger.seed(
      opening=CATEGORIZED_OPENING,
      runs=[
        booked(9, 7, [vacation_line(2), vacation_line(1, "extra_paid"), vacation_line(3, "saved"), vacation_line(1, "unpaid")]),
        booked(10, 2, [vacation_line(1, "advance"), vacation_line(1, "saved", "2025")]),
      ],
    )
    assert (await ledger.sync("2026-11-13"))["ok"] is True
    row = (await ledger.rows())[0]
    # paid: 2 + 1 (extra paid joins the paid pool) + 8 pre-cutover
    assert row["taken_days"] == 11
    assert row["unpaid_days"] == 4
    assert row["advance_days"] == 2
    # 3 unnamed saved days: 2024 (2) first, then 1 from 2025; plus 1 named 2025.
    assert row["saved_days_taken"] == {"2024": 2, "2025": 2}
    # The seed is never reduced in place (idempotent recompute).
    assert row["saved_days"] == {"2024": 2, "2025": 5}

  async def test_skips_a_booked_run_whose_avvikelseperiod_ended_on_or_before_the_as_of_date(self, ledger: Ledger) -> None:
    # previous_month: the September run deducts August. With the default as-of (the day before cutover, Aug 31)
    # August is already inside the balance; an explicit as-of of Jul 31 says it is not.
    september = booked(9, 3, [vacation_line(3)], ("2026-08-01", "2026-08-31"))
    october = booked(10, 1, [vacation_line(1)], ("2026-09-01", "2026-09-30"))
    # The TS re-queued a second world; here the first is rolled back (a booked run locks the opening balance).
    first_world = await ledger.session.begin_nested()
    await ledger.seed(opening=CATEGORIZED_OPENING, runs=[september, october])
    assert (await ledger.sync("2026-11-13"))["ok"] is True
    assert (await ledger.rows())[0]["taken_days"] == 8 + 1
    await first_world.rollback()

    explicit = Ledger(ledger.session, ledger.user, ledger.company)
    await explicit.seed(opening={**CATEGORIZED_OPENING, "vacation_as_of_date": "2026-07-31"}, runs=[september, october])
    assert (await explicit.sync("2026-11-13"))["ok"] is True
    assert (await explicit.rows())[0]["taken_days"] == 8 + 3 + 1

  async def test_buckets_a_run_into_the_vacation_year_its_avvikelseperiod_ends_in_not_its_pay_month(self, ledger: Ledger) -> None:
    # Apr-Mar years under previous_month: the April 2026 run deducts March leave, which belongs to the year that
    # started 2025-04-01. The May run deducts April leave and opens the new year.
    await ledger.seed(
      basis="statutory_apr_mar",
      open_rows=[{"vacation_year_start": "2025-04-01", "entitled_days": 25, "accrued_days": 25, "taken_days": 0, "saved_days": {}, "forced_payout_days": 0}],
      runs=[booked(4, 2, [vacation_line(2)], ("2026-03-01", "2026-03-31")), booked(5, 1, [vacation_line(1)], ("2026-04-01", "2026-04-30"))],
    )
    assert (await ledger.sync("2026-05-20"))["ok"] is True
    by_year = {r["vacation_year_start"]: r for r in await ledger.rows()}
    assert by_year["2025-04-01"]["taken_days"] == 2
    assert by_year["2026-04-01"]["taken_days"] == 1

  async def test_is_idempotent_a_second_sync_over_the_same_booked_runs_yields_the_same_row(self, ledger: Ledger) -> None:
    await ledger.seed(opening=CATEGORIZED_OPENING, runs=[booked(9, 4, [vacation_line(1), vacation_line(2, "saved"), vacation_line(1, "unpaid")])])
    await ledger.sync("2026-10-13")
    first = (await ledger.rows())[0]
    await ledger.sync("2026-10-13")
    assert (await ledger.rows())[0] == first

  async def test_reads_a_legacy_opening_row_and_legacy_booked_rows_exactly_as_before(self, ledger: Ledger) -> None:
    await ledger.seed(
      opening={
        "cutover_date": "2026-07-01",
        "vacation_paid_days_remaining": 12.5,
        "vacation_days_taken_this_year": 7,
        "vacation_saved_days_by_year": {"2025": 5},
      },
      runs=[booked(7, 2)],
    )
    assert (await ledger.sync("2026-07-13"))["ok"] is True
    row = (await ledger.rows())[0]
    assert row["entitled_days"] == 19.5
    assert row["taken_days"] == 9
    assert row["unpaid_days"] == 0
    assert row["advance_days"] == 0
    assert row["saved_days_taken"] == {}


class TestComputeEntitledDays:
  @pytest.mark.parametrize(
    ("year_start", "employment_start", "paid_days"),
    [
      ("2026-01-01", "2020-03-01", 25),
      ("2026-01-01", "2026-01-01", 25),
      # 214 of 365 days: 14.66, rounded up.
      ("2026-01-01", "2026-06-01", 15),
      # A leap year divides by 366: 184/366 x 25 = 12.57.
      ("2028-01-01", "2028-07-01", 13),
      # Always up: one day employed earns a paid day, 364 of 365 earn all 25.
      ("2026-01-01", "2026-12-31", 1),
      ("2026-01-01", "2026-01-02", 25),
      # Hired after the year: nothing earned in it.
      ("2026-01-01", "2027-02-01", 0),
    ],
  )
  def test_calendar_basis_the_year_is_its_own_intjanandear(self, year_start: str, employment_start: str, paid_days: int) -> None:
    assert compute_entitled_days("calendar", year_start, 25, employment_start) == paid_days

  @pytest.mark.parametrize(("employment_start", "paid_days"), [("2015-01-01", 25), ("2025-05-19", 22), ("2026-04-01", 0)])
  def test_statutory_basis_the_year_before_the_semesterar_is_the_intjanandear(self, employment_start: str, paid_days: int) -> None:
    assert compute_entitled_days("statutory_apr_mar", "2026-04-01", 25, employment_start) == paid_days

  # Employed through 30 June 2026: 181 of 365 days, 12.40, rounded up.
  @pytest.mark.parametrize(("employment_end", "paid_days"), [("2026-06-30", 13), ("2025-12-31", 0), ("2027-03-31", 25)])
  def test_an_employment_end_inside_the_intjanandear_ends_the_employed_days(self, employment_end: str, paid_days: int) -> None:
    assert compute_entitled_days("calendar", "2026-01-01", 25, "2020-03-01", employment_end) == paid_days

  def test_a_kollektivavtal_entitlement_above_25_days_pro_rates_the_same_way(self) -> None:
    # 214/365 x 30 = 17.59.
    assert paid_days_earned_in("2026-01-01", "2027-01-01", 30, "2026-06-01") == 18
