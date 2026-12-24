"""Port of src/lib/salary/__tests__/run-calculation-golden.test.ts (4 cases): realistic runs through the real
calculation, engine, derivations and tax-table parsing on real rows. The expected values are Accounted's own snapshot
(tests/parity/salary/run_calculation_golden.expected.json.gz, converted by docs/port/tools/parity/convert_payroll_golden.py).

They pin, to the öre, every engine call (the input and the line set it priced) and every stored row the calculation
leaves behind: run totals and calculation_params, roster rows with their calculation trace, and payslip lines. The
stored state is compared, not the statements, so table order does not count, generated line ids are masked and a NULL
column reads the same as an absent one. Columns Accounted's fixture rows never had are left out, each pinned to its
default.

Coverage: monthly, part-time, hourly and sidoinkomst employees; F-skatt; tax tables 30-34 across columns 1 and 2;
jämkning with a review override; the 67+ reduced and the youth avgifter (and an employee either side of each
threshold); sick leave with karens, återinsjuknande across the month boundary and a partial day; VAB with year-to-date
dates; parental leave; unpaid leave; bilförmån reduced by the employee's payment; kostförmån; löneväxling and union fee
as recurring lines; OB premiums for hourly and monthly employees; a mid-month start; engångsskatt; the engine's
semesterersättning row next to a manual one; öresavrundning; cutover opening balances and prior-run YTD; a
previous-month deviation window under the calendar-day and annual-hourly conventions; a stale pay type snapshot; a
refused benefit payment; and an empty roster.
"""

import gzip
import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from api.tests.salary.payroll_fixtures import PayrollDb, Row, absence, draft_run, employee, line, payroll_db, roster_row, worked

__all__ = ["payroll_db"]

pytestmark = pytest.mark.asyncio

GOLDEN = json.loads(gzip.decompress((Path(__file__).parents[1] / "parity/salary/run_calculation_golden.expected.json.gz").read_bytes()))

RUN_A, PRIOR_A = "run-a-2026-09", "run-a-2026-08"
RUN_B, PRIOR_B = "run-b-2026-10", "run-b-2026-09"
RUN_C = "run-c-2026-09"
RUN_D = "run-d-2026-09"

NET_DEDUCTION = {"is_taxable": False, "is_avgift_basis": False, "is_vacation_basis": False, "is_net_deduction": True}
TAX_FREE = {"is_taxable": False, "is_avgift_basis": False, "is_vacation_basis": False}


def benefit(benefit_id: str, employee_id: str, benefit_type: str, description: str, monthly_value: float, **fields: Any) -> Row:
  return {
    "id": benefit_id,
    "employee_id": employee_id,
    "benefit_type": benefit_type,
    "description": description,
    "monthly_value": monthly_value,
    "is_active": True,
    "valid_from": "2026-01-01",
    "created_at": "2026-01-02T08:00:00Z",
    **fields,
  }


def recurring(line_id: str, employee_id: str, item_type: str, description: str, amount: float, **fields: Any) -> Row:
  return {
    "id": line_id,
    "employee_id": employee_id,
    "item_type": item_type,
    "description": description,
    "amount": amount,
    "is_active": True,
    "valid_from": "2026-01-01",
    "created_at": "2026-01-02T08:00:00Z",
    **fields,
  }


def premium_rule(rule_id: str, name: str, days: list[int], start: str, end: str, percent: float, item_type: str, priority: int, **fields: Any) -> Row:
  return {
    "id": rule_id,
    "name": name,
    "applies_to_all_employees": True,
    "applies_to_employee_ids": [],
    "day_of_week": days,
    "start_time": start,
    "end_time": end,
    "premium_percent": percent,
    "item_type": item_type,
    "priority": priority,
    "is_active": True,
    **fields,
  }


def scenario_a() -> dict[str, list[Row]]:
  """A September run, pay month = deviation month, default conventions, öresavrundning on, OB rules."""
  anna = employee("emp-anna", first_name="Anna", monthly_salary=42000)
  bertil = employee(  # 67 at the start of 2026: reduced avgifter
    "emp-bertil",
    first_name="Bertil",
    personnummer="195805120000",
    monthly_salary=38000,
    employment_degree=80,
    hours_per_week=32,
    workdays_per_week=4,
    tax_table_number=32,
    tax_column=2,
  )
  cecilia = employee(  # 20 at the start of 2026: youth avgifter
    "emp-cecilia",
    first_name="Cecilia",
    personnummer="200502010000",
    salary_type="hourly",
    monthly_salary=None,
    hourly_rate=185.5,
    tax_table_number=34,
    vacation_rule="semesterersattning",
  )
  david = employee(
    "emp-david",
    first_name="David",
    personnummer="197911030000",
    monthly_salary=28000,
    employment_degree=50,
    hours_per_week=20,
    is_sidoinkomst=True,
    tax_table_number=None,
  )
  erik = employee(  # 23 at the start of 2026: just past youth
    "emp-erik", first_name="Erik", personnummer="200211300000", monthly_salary=35000, employment_start="2026-09-15"
  )
  fia = employee("emp-fia", first_name="Fia", personnummer="198807070000", monthly_salary=20000, f_skatt_status="f_skatt", tax_table_number=None)
  gustav = employee(  # 66 at the start of 2026: just under 67
    "emp-gustav",
    first_name="Gustav",
    personnummer="195912310000",
    monthly_salary=31500,
    tax_table_number=30,
    jamkning_percentage=25,
    jamkning_valid_from="2026-01-01",
    jamkning_valid_to="2026-12-31",
  )
  roster = [anna, bertil, cecilia, david, erik, fia, gustav]
  sre = {emp["id"]: f"sre-{RUN_A}-{emp['id']}" for emp in roster}
  overrides = {"emp-gustav": {"tax_withheld_override": 9000, "override_reason": "Jämkningsbeslut, rättat i granskning"}}
  return {
    "company_settings": [{"salary_net_rounding": True, "salary_calculation_policy": {}}],
    "salary_runs": [draft_run(RUN_A, 2026, 9, "2026-09-25"), draft_run(PRIOR_A, 2026, 8, "2026-08-25", status="booked")],
    "employees": roster,
    "salary_run_employees": [
      *(roster_row(RUN_A, emp, **overrides.get(emp["id"], {})) for emp in roster),
      # The August run, counted in YTD.
      roster_row(PRIOR_A, anna, gross_salary=42000, tax_withheld=10512, net_salary=31488, calculation_breakdown={"steps": []}),
      roster_row(
        PRIOR_A,
        gustav,
        gross_salary=31500,
        tax_withheld=7875,
        tax_withheld_override=8000,
        override_reason="Rättat",
        net_salary=23625,
        calculation_breakdown={"steps": []},
      ),
    ],
    "salary_line_items": [
      line(sre["emp-anna"], "li-anna-base", "monthly_salary", "Grundlön", 42000),
      line(sre["emp-anna"], "li-anna-bonus", "bonus", "Bonus Q3", 5000, sort_order=10, one_off_tax_percent=34),
      line(sre["emp-anna"], "li-anna-vacation", "vacation", "Semester 2 dagar", 336, quantity=2, is_vacation_basis=False, sort_order=20),
      # Rows a previous calculation derived: each is replaced.
      line(sre["emp-anna"], "li-anna-old-karens", "sick_karens", "Karensavdrag", -1234.56, is_gross_deduction=True, sort_order=100),
      line(
        sre["emp-anna"],
        "li-anna-old-car",
        "benefit_car",
        "Bilförmån (gammal)",
        3900,
        is_vacation_basis=False,
        sort_order=200,
        source_benefit_id="ben-anna-car",
      ),
      line(
        sre["emp-anna"],
        "li-anna-old-union",
        "net_deduction_union",
        "Fackavgift (gammal)",
        -400,
        **NET_DEDUCTION,
        sort_order=250,
        source_recurring_line_id="rec-anna-union",
      ),
      line(sre["emp-anna"], "li-anna-old-rounding", "oresavrundning", "Öresavrundning", 0.4, **TAX_FREE, sort_order=900),
      line(sre["emp-bertil"], "li-bertil-base", "monthly_salary", "Grundlön", 30400),
      line(sre["emp-cecilia"], "li-cecilia-base", "hourly_salary", "Timlön", 0),
      line(
        sre["emp-cecilia"],
        "li-cecilia-old-sem",
        "semesterersattning",
        "Semesterersättning",
        999,
        is_vacation_basis=False,
        sort_order=50,
        calculation_source="vacation_compensation",
      ),
      line(sre["emp-cecilia"], "li-cecilia-old-ob", "ob_weekend", "OB helg (gammal)", 120, sort_order=300),
      line(sre["emp-david"], "li-david-base", "monthly_salary", "Grundlön", 14000),
      line(sre["emp-david"], "li-david-advance", "net_deduction_advance", "Löneförskott", -2000, **NET_DEDUCTION, sort_order=30),
      line(sre["emp-erik"], "li-erik-base", "monthly_salary", "Grundlön", 35000),
      line(sre["emp-erik"], "li-erik-trakt", "traktamente_taxfree", "Traktamente Göteborg", 290, quantity=1, **TAX_FREE, sort_order=30),
      line(sre["emp-fia"], "li-fia-base", "monthly_salary", "Grundlön", 20000),
      line(sre["emp-gustav"], "li-gustav-base", "monthly_salary", "Grundlön", 31500),
      # A semesterersättning the operator entered: it survives and is priced.
      line(
        sre["emp-gustav"],
        "li-gustav-manual-sem",
        "semesterersattning",
        "Semesterersättning sparade dagar",
        2500,
        is_vacation_basis=False,
        sort_order=60,
      ),
      # A line of the August run: untouched.
      line(f"sre-{PRIOR_A}-emp-anna", "li-prior-anna-base", "monthly_salary", "Grundlön", 42000),
    ],
    "employee_opening_balances": [
      {
        "id": "ob-bertil",
        "employee_id": "emp-bertil",
        "cutover_date": "2026-03-01",
        "ytd_gross": 60800,
        "ytd_tax": 7400,
        "ytd_net": 53400,
        "karens_periods_adjustment": 2,
      }
    ],
    "salary_absence_days": [
      # Anna: sick 27-28 Aug, sick again 1 Sep (återinsjuknande), a new period on 21 Sep ending with a half day; two
      # spring periods for the högriskskydd count.
      *absence(
        "emp-anna",
        [
          ("2026-03-10", "sick"),
          ("2026-03-11", "sick"),
          ("2026-05-19", "sick", 4),
          ("2026-08-27", "sick"),
          ("2026-08-28", "sick"),
          ("2026-09-01", "sick"),
          ("2026-09-02", "sick"),
          ("2026-09-21", "sick"),
          ("2026-09-22", "sick", 4),
        ],
      ),
      # Bertil (four-day week, 8 h days): VAB this month on top of three earlier VAB dates, one sick day.
      *absence(
        "emp-bertil",
        [
          ("2026-02-10", "vab"),
          ("2026-02-11", "vab"),
          ("2026-02-12", "vab"),
          ("2026-09-15", "vab"),
          ("2026-09-16", "vab", 4),
          ("2026-09-29", "sick"),
        ],
      ),
      # David (4 h days): two days of unpaid leave.
      *absence("emp-david", [("2026-09-14", "unpaid_leave", 4), ("2026-09-15", "unpaid_leave", 4)]),
      # Erik: parental leave the last days of the month, a prior-year parental date outside every window.
      *absence("emp-erik", [("2025-12-18", "parental"), ("2026-09-24", "parental"), ("2026-09-25", "parental")]),
    ],
    "salary_worked_days": [
      *worked(
        "emp-cecilia",
        [
          ("2026-09-01", 8, "08:00:00", "16:30:00"),
          ("2026-09-02", 8, "14:00:00", "22:00:00"),
          ("2026-09-05", 6, "10:00:00", "16:00:00"),
          ("2026-09-08", 8),
          ("2026-09-09", 7.5),
          ("2026-09-11", 8, "22:00:00", "06:00:00"),
          ("2026-10-01", 8, "08:00:00", "16:00:00"),  # next month: outside the window
        ],
      ),
      # Gustav (monthly) works a Sunday: OB on his derived hourly rate.
      *worked("emp-gustav", [("2026-09-06", 4, "10:00:00", "14:00:00")]),
    ],
    "shift_premium_rules": [
      premium_rule("rule-evening", "OB kväll", [1, 2, 3, 4, 5], "18:00:00", "22:00:00", 30, "ob_weekday_evening", 1),
      premium_rule("rule-weekend", "OB helg", [6, 7], "00:00:00", "00:00:00", 50, "ob_weekend", 2),
      premium_rule("rule-night", "OB natt", [1, 2, 3, 4, 5, 6, 7], "22:00:00", "06:00:00", 40, "ob_night", 3),
      premium_rule("rule-archived", "Gammal OB", [1, 2, 3, 4, 5], "06:00:00", "18:00:00", 100, "ob_weekday_evening", 9, is_active=False),
    ],
    "employee_benefits": [
      benefit("ben-anna-car", "emp-anna", "car", "Bilförmån Volvo XC40", 4210),
      benefit(
        "ben-anna-old-phone",
        "emp-anna",
        "other",
        "Telefon (avslutad)",
        150,
        valid_from="2025-01-01",
        valid_to="2026-06-30",
        created_at="2025-01-02T08:00:00Z",
      ),
      benefit("ben-bertil-lunch", "emp-bertil", "meals", "Kostförmån lunch", 1240),
      benefit("ben-bertil-housing-inactive", "emp-bertil", "housing", "Bostadsförmån (inaktiv)", 3000, is_active=False, created_at="2026-01-03T08:00:00Z"),
      benefit(
        "ben-gustav-wellness",
        "emp-gustav",
        "wellness",
        "Massage",
        450,
        valid_from="2026-09-01",
        valid_to="2026-12-31",
        created_at="2026-08-20T08:00:00Z",
      ),
      benefit("ben-gustav-bike", "emp-gustav", "bike", "Förmånscykel", 0, created_at="2026-08-21T08:00:00Z"),
    ],
    "employee_recurring_lines": [
      recurring("rec-anna-union", "emp-anna", "net_deduction_union", "Fackavgift Unionen", -450),
      recurring("rec-anna-car-payment", "emp-anna", "net_deduction_benefit_payment", "Egen betalning bilförmån", -500, created_at="2026-01-03T08:00:00Z"),
      recurring(
        "rec-bertil-lonevaxling",
        "emp-bertil",
        "gross_deduction_pension",
        "Löneväxling tjänstepension",
        -3000,
        account_number="7412",
        valid_from="2026-04-01",
        created_at="2026-03-20T08:00:00Z",
      ),
      recurring(
        "rec-erik-future",
        "emp-erik",
        "net_deduction_other",
        "Personalfest (från oktober)",
        -300,
        valid_from="2026-10-01",
        created_at="2026-09-20T08:00:00Z",
      ),
      recurring("rec-gustav-ended", "emp-gustav", "net_deduction_other", "Avbetalning (slut)", -1000, valid_to="2026-08-31"),
    ],
  }


def september_workdays(first: int, last: int) -> list[str]:
  return [f"2026-09-{day:02d}" for day in range(first, last + 1) if date(2026, 9, day).weekday() < 5]


def scenario_b() -> dict[str, list[Row]]:
  """An October run paid on September's deviations, with the calendar-day, annual-hourly and partial-month conventions,
  nearest rounding, a stale pay-type snapshot and an hourly employee without registered hours."""
  hanna = employee("emp-hanna", first_name="Hanna", personnummer="199002020000", monthly_salary=45000, tax_table_number=31)
  ivar = employee("emp-ivar", first_name="Ivar", personnummer="198612120000", monthly_salary=33000, tax_table_number=31)
  jonas = employee(
    "emp-jonas", first_name="Jonas", personnummer="199906060000", salary_type="hourly", monthly_salary=None, hourly_rate=210, tax_table_number=31
  )
  karin = employee("emp-karin", first_name="Karin", personnummer="198303030000", monthly_salary=39000, employment_end="2026-10-15", tax_table_number=31)
  return {
    "company_settings": [
      {
        "salary_net_rounding": True,
        "salary_calculation_policy": {
          "sick_rate": "annual_hourly",
          "long_leave": "calendar_after_five_workdays",
          "partial_month": "annual_calendar_days",
          "net_rounding": "nearest",
        },
      }
    ],
    "salary_runs": [
      draft_run(RUN_B, 2026, 10, "2026-10-23", deviation_period_start="2026-09-01", deviation_period_end="2026-09-30"),
      draft_run(PRIOR_B, 2026, 9, "2026-09-25", status="paid"),
    ],
    "employees": [hanna, ivar, jonas, karin],
    "salary_run_employees": [
      roster_row(RUN_B, hanna),
      # Ivar moved from hourly to monthly pay after he joined the run.
      roster_row(RUN_B, ivar, salary_type="hourly"),
      roster_row(RUN_B, jonas, hours_worked=120),
      roster_row(RUN_B, karin),
      roster_row(PRIOR_B, hanna, gross_salary=45000, tax_withheld=12000, net_salary=33000, calculation_breakdown={"steps": []}),
    ],
    "salary_line_items": [
      line(f"sre-{RUN_B}-emp-hanna", "li-hanna-base", "monthly_salary", "Grundlön", 45000),
      line(f"sre-{RUN_B}-emp-ivar", "li-ivar-old-base", "hourly_salary", "Timlön", 0),
      line(f"sre-{RUN_B}-emp-jonas", "li-jonas-base", "hourly_salary", "Timlön", 25200, quantity=120, unit_price=210),
      line(f"sre-{RUN_B}-emp-karin", "li-karin-base", "monthly_salary", "Grundlön", 39000),
    ],
    "salary_absence_days": [
      # Hanna: two weeks of parental leave with registered days either side of the window (they decide the episode
      # length, never deducted), and a VAB half day.
      *absence(
        "emp-hanna",
        [
          ("2026-08-31", "parental"),
          *((day, "parental") for day in september_workdays(7, 18)),
          ("2026-09-24", "vab", 4),
          ("2026-10-01", "parental"),
          ("2026-10-02", "parental"),
        ],
      ),
      # Karin: sick from 7 September to the end of the month, past day 14.
      *absence("emp-karin", [(day, "sick") for day in september_workdays(7, 30)]),
    ],
    # Registered in October, outside the deviation window.
    "salary_worked_days": worked("emp-jonas", [("2026-10-05", 8)]),
  }


def scenario_c() -> dict[str, list[Row]]:
  """A benefit payment the payslip cannot attribute."""
  lars = employee("emp-lars", first_name="Lars", monthly_salary=36000)
  maja = employee("emp-maja", first_name="Maja", monthly_salary=41000)
  return {
    "salary_runs": [draft_run(RUN_C, 2026, 9, "2026-09-25")],
    "employees": [lars, maja],
    "salary_run_employees": [roster_row(RUN_C, lars), roster_row(RUN_C, maja)],
    "employee_benefits": [
      benefit("ben-maja-car", "emp-maja", "car", "ben-maja-car", 3500),
      benefit("ben-maja-housing", "emp-maja", "housing", "ben-maja-housing", 2500),
    ],
    "employee_recurring_lines": [recurring("rec-maja-payment", "emp-maja", "net_deduction_benefit_payment", "Egen betalning förmån", -800)],
  }


# What Postgres stores that Accounted's fixture rows (plain objects) did not carry: never compared, or left out where the
# snapshot has no such column and the row holds the column's default.
BOOKKEEPING_COLUMNS = ("created_at", "updated_at", "user_id")
COLUMN_DEFAULTS: dict[str, Any] = {
  "voucher_series": "A",
  "is_correction": False,
  "payment_file_version": 1,
  "extra_tax_withheld": 0,
  "benefits_adjusted": False,
  "personnel_category": "tjansteman",
  "settles_variable_vacation_pay": False,
}


def without_nulls(value: Any) -> Any:
  if isinstance(value, dict):
    return {key: without_nulls(v) for key, v in value.items() if v is not None}
  return [without_nulls(v) for v in value] if isinstance(value, list) else value


async def stored(db: PayrollDb, table: str) -> list[Row]:
  return [{key: value for key, value in without_nulls(row).items() if key not in BOOKKEEPING_COLUMNS} for row in await db.rows(table)]


def like(rows: list[Row], golden: list[Row]) -> list[Row]:
  """The rows by id, without the defaults of columns the matching golden row has no value for."""
  columns = {row["id"]: row.keys() for row in golden}
  return [
    {key: value for key, value in row.items() if key in columns.get(row["id"], ()) or key not in COLUMN_DEFAULTS or value != COLUMN_DEFAULTS[key]}
    for row in sorted(rows, key=lambda row: row["id"])
  ]


def in_order(rows: list[Row]) -> list[Row]:
  return sorted(rows, key=lambda row: (row["salary_run_employee_id"], row["sort_order"], row["item_type"], row["description"]))


def kept_sorted(engine_lines: list[Row], kept: int) -> list[Row]:
  """The engine's lines with the payslip's own (the first `kept`) in a fixed order: the calculation reads those by ctid,
  which is no insertion order once Postgres reuses freed space. The derived lines after them keep the order they came in."""
  return sorted(engine_lines[:kept], key=lambda li: json.dumps(li, sort_keys=True)) + engine_lines[kept:]


async def assert_golden(db: PayrollDb, scenario: str, run_id: str) -> None:
  golden = GOLDEN[scenario]
  db.company_name = f"company-{scenario.lower()}"
  result = await db.calculate(run_id)
  assert result.ok, result.details
  assert result.run is not None
  assert {"ok": True, "run_id": db.named(str(result.run["id"])), "warnings": result.warnings} == golden["result"]

  calls = [{"input": without_nulls(call["input"]), "line_items": without_nulls(call["line_items"])} for call in db.engine_calls]
  assert [call["input"] for call in calls] == [call["input"] for call in golden["engine_calls"]]
  kept = {(row["item_type"], row["amount"]) for row in golden["salary_line_items"] if row["id"] != "<generated>"}
  kept_counts = [sum((li["itemType"], li["amount"]) in kept for li in call["line_items"]) for call in golden["engine_calls"]]
  assert [kept_sorted(call["line_items"], n) for call, n in zip(calls, kept_counts, strict=True)] == [
    kept_sorted(call["line_items"], n) for call, n in zip(golden["engine_calls"], kept_counts, strict=True)
  ]

  assert like(await stored(db, "salary_runs"), golden["salary_runs"]) == golden["salary_runs"]

  roster = sorted(await stored(db, "salary_run_employees"), key=lambda r: r["id"])
  assert [(row.pop("calculation_breakdown", None) or {}).get("steps", []) for row in roster] == [r["steps"] for r in golden["salary_run_employees"]]
  golden_roster = [r["row"] for r in golden["salary_run_employees"]]
  assert like(roster, golden_roster) == golden_roster

  seeded = {row["id"] for row in golden["salary_line_items"]}
  lines = [{**row, "id": row["id"] if row["id"] in seeded else "<generated>"} for row in await stored(db, "salary_line_items")]
  assert in_order(like(lines, golden["salary_line_items"])) == in_order(golden["salary_line_items"])


class TestRunSalaryCalculationGoldenPayrollFixture:
  async def test_a_a_september_run_with_absence_benefits_recurring_lines_ob_and_oresavrundning(self, payroll_db: PayrollDb) -> None:
    await payroll_db.seed(scenario_a())
    # Someone else's absence in the same company: never read for the roster.
    await payroll_db.seed({"employees": [employee("emp-not-on-run")], "salary_absence_days": absence("emp-not-on-run", [("2026-09-10", "sick")])})
    await assert_golden(payroll_db, "A", RUN_A)

  async def test_b_an_october_run_on_september_deviations_under_the_calendar_and_annual_hourly_conventions(self, payroll_db: PayrollDb) -> None:
    await payroll_db.seed(scenario_b())
    await assert_golden(payroll_db, "B", RUN_B)

  async def test_c_a_benefit_payment_that_cannot_be_attributed_refuses_the_run_by_name(self, payroll_db: PayrollDb) -> None:
    await payroll_db.seed(scenario_c())
    result = await payroll_db.calculate(RUN_C)
    assert {"code": result.code, "details": result.details, "ok": result.ok} == GOLDEN["C"]["result"]

  async def test_d_an_empty_roster_freezes_all_zero_totals_and_the_calculation_params(self, payroll_db: PayrollDb) -> None:
    await payroll_db.seed(
      {"company_settings": [{"salary_net_rounding": False, "salary_calculation_policy": {}}], "salary_runs": [draft_run(RUN_D, 2026, 9, "2026-09-25")]}
    )
    await assert_golden(payroll_db, "D", RUN_D)
