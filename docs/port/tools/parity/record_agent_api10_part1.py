"""Record the salary run structure operations from Accounted (agent.api.10 part 1, PLAN §6.2).

docs/port/tools/parity/setup.sh                                # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_agent_api10_part1.py     # writes tests/parity/agent/api10_part1_*.expected.json.gz"""

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/agent"

ID = "7c2b0000-0000-4000-8000-000000000001"
OTHER = "7c2b0000-0000-4000-8000-000000000002"
LIST = "salary-runs.list"
ADD, REMOVE, LINE, UNLINE, CORRECT, PAID = STAGING = [
  f"salary-runs.{verb}" for verb in ("employees.add", "employees.remove", "lines.create", "lines.delete", "correct", "mark-paid")
]
IDS = [LIST, *STAGING]

RUN = {"salary_run_id": ID}
EMPLOYEE = {**RUN, "employee_id": OTHER}
BONUS = {**EMPLOYEE, "item_type": "bonus", "description": "Kvartalsbonus Q2", "amount": 5000}
TEXT = {**EMPLOYEE, "item_type": "text", "description": "  Lönen består av\nfast lön  "}
SETTLES = {**EMPLOYEE, "item_type": "semesterersattning", "description": "Semesterlön", "settles_variable_vacation_pay": True}

ITEM_TYPES = (
  *("hourly_salary", "monthly_salary", "commission", "overtime", "overtime_50", "ob_weekday_evening", "sick_day2_14", "vab", "vacation"),
  *("benefit_meals", "benefit_car", "gross_deduction_pension", "net_deduction_advance", "traktamente_taxfree", "mileage_taxable"),
  *("expense_reimbursement", "semesterersattning", "oresavrundning", "correction", "other", "text", "tips", "", None, 1),
)

TITLES: list[list[Any]] = [
  *([op, EMPLOYEE] for op in (ADD, REMOVE)),
  [UNLINE, {**RUN, "salary_line_item_id": OTHER}],
  *([op, RUN] for op in (CORRECT, PAID)),
  *([LINE, {**BONUS, "amount": amount}] for amount in (5000, 1234.565, -2000, -1.005, 0, 0.5, 1e6, 1005.1, 0.004)),
  [LINE, {key: value for key, value in BONUS.items() if key != "amount"}],
  [LINE, TEXT],
  [LINE, {**TEXT, "amount": 0}],
  [LINE, {**SETTLES, "amount": 812.5}],
  [LINE, SETTLES],
  [LINE, {**SETTLES, "settles_variable_vacation_pay": False, "amount": 812.5}],
]

PARSED: list[list[Any]] = [
  *([op, body] for op in IDS for body in ({}, RUN, EMPLOYEE, {**EMPLOYEE, "unknown": 1}, {"salary_run_id": "x"}, {"salary_run_id": None})),
  *([LIST, {"period_year": year}] for year in (2020, 2100, 2019, 2101, "2026", 2026.5, "x", "", None)),
  *([LIST, {"period_month": month}] for month in (1, 12, 0, 13, "9", 2.5, None)),
  *([LIST, {"status": status}] for status in ("draft", "review", "approved", "paid", "booked", "corrected", "cancelled", "", None)),
  *([LIST, {"limit": limit}] for limit in (1, 100, 101, 0, "10", 2.5, None)),
  *([LIST, {"cursor": cursor}] for cursor in ("abc", "", None, 1)),
  [LIST, {"period_year": "2026", "period_month": "9", "status": "draft", "limit": "10", "cursor": "c"}],
  *([ADD, {**EMPLOYEE, "hours_worked": hours}] for hours in (0, 120.5, -1, "8", None)),
  *([op, {**RUN, "employee_id": "anna"}] for op in (ADD, REMOVE, LINE)),
  *([UNLINE, {**RUN, "salary_line_item_id": line}] for line in (OTHER, "line-1", None)),
  *([PAID, {**RUN, "confirm_payment_date_ahead": confirm}] for confirm in (True, False, "true", None)),
  *([LINE, body] for body in (BONUS, TEXT, SETTLES, {**BONUS, "is_taxable": False}, {**BONUS, "salary_run_employee_id": OTHER})),
  *([LINE, {**BONUS, "item_type": item_type}] for item_type in ITEM_TYPES),
  *([LINE, {**BONUS, "description": text}] for text in ("", "x" * 500, "x" * 501, None, 1)),
  *([LINE, {**BONUS, key: value}] for key in ("quantity", "unit_price", "amount") for value in (0, -1.5, 1234.565, "1", None)),
  *([LINE, {**BONUS, "account_number": account}] for account in ("7210", "721", "72100", "72a0", 7210, "", None)),
  *([LINE, {**BONUS, "sort_order": order}] for order in (0, 5, -1, 1.5, "1", None)),
  *([LINE, {**BONUS, "one_off_tax_percent": percent}] for percent in (0, 30, 33.3, 100, 101, -1, "30", None)),
  *([LINE, {**BONUS, "vacation_category": category}] for category in ("paid", "extra_paid", "saved", "unpaid", "advance", "sick", None)),
  *([LINE, {**BONUS, "vacation_category": "saved", "vacation_saved_year": year}] for year in ("2024", "24", 2024, "", None)),
  *([LINE, {**SETTLES, "settles_variable_vacation_pay": settles}] for settles in (False, "true", None)),
]


def record(export: str, name: str, cases: list[list[Any]]) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json") as fixture:
    json.dump({"cases": [{"args": args} for args in cases]}, fixture)
    fixture.flush()
    out = OUT / f"api10_part1_{name}.expected.json.gz"
    # react-server: the services the operations import are server-only.
    command = ["node", str(HERE / "run.mjs"), "parity:agent_api10_part1_oracle.ts", export, fixture.name, "--conditions", "react-server", "--out", str(out)]
    subprocess.run(command, check=True)


record("ids", "ids", [[]])
record("shape", "shapes", [[op] for op in IDS])
record("inputOutline", "input_fields", [[op] for op in IDS])
record("outputOutline", "output_fields", [[op] for op in IDS])
record("title", "titles", TITLES)
record("parse", "inputs", PARSED)
print(len(PARSED), "inputs")
