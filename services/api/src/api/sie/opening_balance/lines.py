"""What setting and correcting a year's ingående balans share (port of src/lib/import/opening-balance/execute-helpers.ts):
the check of the typed lines and the accounts the chart lacks."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.bas_reference import get_bas_reference
from api.accounts.ops import db_message, failure
from api.bookkeeping.line_balance import line_balance
from api.invoices.service import OperationOutcome
from api.parties.rows import insert_many_returning, select_rows


@dataclass(frozen=True, slots=True)
class ValidOpeningBalance:
  lines: list[dict[str, Any]]
  total_debit: Decimal
  total_credit: Decimal


def validate_opening_balance_lines(lines: Sequence[Mapping[str, Any]], *, balance_sheet_only: bool = False) -> ValidOpeningBalance | OperationOutcome:
  """validateOpeningBalanceLines: the lines without the zero rows, or the failure. At least two lines, no result account
  (class 3-8), debit equal to credit. `balance_sheet_only` refuses class 0 and 9 too, as the API doors do."""
  valid = [dict(line) for line in lines if line["debit_amount"] > 0 or line["credit_amount"] > 0]
  if len(valid) < 2:
    return failure("OB_TOO_FEW_LINES")
  numbers = [str(line["account_number"]) for line in valid]
  result_accounts = [number for number in numbers if number[0] in "345678"]
  if result_accounts:
    return failure("OB_PNL_ACCOUNT", details={"accounts": result_accounts[:5]})
  balance = line_balance(valid)
  if balance.difference != 0:
    details = {"totalDebit": float(balance.total_debit), "totalCredit": float(balance.total_credit), "diff": float(balance.difference)}
    return failure("OB_UNBALANCED", details=details)
  outside = [number for number in numbers if number[0] not in "12"]
  if balance_sheet_only and outside:
    return failure("OB_NON_BALANCE_SHEET_ACCOUNT", details={"accounts": outside[:5]})
  return ValidOpeningBalance(valid, balance.total_debit, balance.total_credit)


async def find_missing_accounts(session: AsyncSession, company_id: UUID, account_numbers: Sequence[str]) -> list[str]:
  """findMissingAccounts: the numbers the company's chart lacks. A dry run lists them as what a commit would activate."""
  chart = await select_rows(session, "chart_of_accounts", {"company_id": company_id}, columns="account_number")
  if chart.error is not None:
    raise chart.error
  existing = {row["account_number"] for row in chart.rows}
  return [number for number in account_numbers if number not in existing]


def _chart_row(number: str) -> dict[str, Any]:
  bas = get_bas_reference(number)
  if bas is not None:
    keys = ("account_number", "account_name", "account_class", "account_group", "account_type", "normal_balance", "description", "sru_code")
    return {key: bas[key] for key in keys}  # type: ignore[literal-required]
  account_class = int(number[0])
  return {
    "account_number": number,
    "account_name": f"Konto {number}",
    "account_class": account_class,
    "account_group": number[:2],
    "account_type": {1: "asset", 2: "liability", 3: "revenue"}.get(account_class, "expense"),
    "normal_balance": "credit" if account_class in (2, 3) else "debit",
    "description": f"Konto {number}",
    "sru_code": None,
  }


async def activate_missing_accounts(session: AsyncSession, company_id: UUID, user_id: UUID, account_numbers: Sequence[str]) -> str | None:
  """activateMissingAccounts: add the accounts the chart lacks, from BAS when it knows them. Answers why it failed."""
  missing = await find_missing_accounts(session, company_id, account_numbers)
  if not missing:
    return None
  common = {"user_id": user_id, "company_id": company_id, "plan_type": "full_bas", "is_active": True, "is_system_account": False}
  written = await insert_many_returning(session, "chart_of_accounts", [{**common, **_chart_row(number), "sort_order": int(number)} for number in missing])
  return db_message(written.error) if written.error is not None else None


def opening_balance_entry_lines(lines: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """buildOpeningBalanceEntryLines."""
  return [
    {
      "account_number": line["account_number"],
      "debit_amount": line["debit_amount"],
      "credit_amount": line["credit_amount"],
      "line_description": f"IB {line['account_number']}",
    }
    for line in lines
  ]
