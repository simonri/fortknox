"""Bankgirot's BG Max file, the bank's camt.054 notification, a budget file read and planned into one budget, and the opening
balance an SIE import kept unbooked, against Accounted's
(docs/port/tools/parity/record_import_export_deposit_and_budget_files.py)."""

from decimal import Decimal
from typing import Any

from api.sie.bgmax.parser import parse_bg_max
from api.sie.budget_file import BudgetFileError, read_sie_budget, read_spreadsheet_budget
from api.sie.budget_import import plan_budget_import
from api.sie.camt054.parser import parse_camt054
from api.sie.opening_balance.sie_file import to_sie_file_opening_balance


def test_bg_max(parity_fixture: Any, assert_parity: Any) -> None:
  # A deduction of nothing is -0 there and 0 here.
  assert_parity(parse_bg_max, parity_fixture("import_export/parse_bg_max.expected.json.gz"), signed_zero=False)


def test_camt054(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(parse_camt054, parity_fixture("import_export/parse_camt054.expected.json.gz"), signed_zero=False)


def _stated_opening_balance(row: dict[str, Any]) -> dict[str, Any] | None:
  file = to_sie_file_opening_balance(row)
  names = {"import_id": "importId", "total_debit": "totalDebit", "total_credit": "totalCredit"}
  return {names.get(key, key): value for key, value in file.items()} if file else None


def test_the_opening_balance_an_sie_file_stated(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(_stated_opening_balance, parity_fixture("import_export/sie_file_opening_balance.expected.json.gz"), signed_zero=False)


def _budget_file(file: str | list[list[Any]], options: dict[str, Any]) -> dict[str, Any]:
  try:
    if isinstance(file, str):
      read = read_sie_budget(file)
    else:
      # The workbook reader answers a spreadsheet's numbers as floats.
      read = read_spreadsheet_budget([[float(cell) if isinstance(cell, Decimal) else cell for cell in row] for row in file])
  except BudgetFileError as error:
    return {"refused": error.code}
  plan = plan_budget_import(
    read,
    year_months=options["yearMonths"],
    chart=options["chart"],
    objects={(dim_no, code) for dim_no, code in (key.split("|") for key in options["objects"])},
    sign=options.get("sign"),
    replace=options["replace"],
    existing=options["existing"],
  )
  rows = [
    {
      "account": row.account,
      "month": row.month,
      "calendarMonth": row.calendar_month,
      "dimensions": dict(row.dimensions),
      "amount": row.amount,
      "line": row.line,
    }
    for row in read.rows
  ]
  years = [{"yearIndex": year["year_index"], "start": year["start"], "end": year["end"]} for year in read.years]
  return {
    "read": {"format": read.format, "rows": rows, "unreadable": read.unreadable, "accountNames": dict(read.account_names), "years": years},
    "plan": {"lines": plan.lines, "summary": plan.summary},
  }


def test_budget_file(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(_budget_file, parity_fixture("import_export/budget_file.expected.json.gz"), signed_zero=False)
