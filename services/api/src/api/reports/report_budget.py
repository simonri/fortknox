"""The budget a report compares with (port of src/lib/budgets/report-budget.ts, accounted#134): the resultatrapport's Budget and
Avvikelse columns and the per-dimension report's budget view.

Whole months only: a window that cuts a month would set part of its actual against the whole month's budget, so it gets no
budget figures and the answer says so (applied: False). The year's own first day counts as a month start."""

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from uuid import UUID

from fastapi import Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.invariants.uuid import is_uuid
from api.money import round_ore
from api.reports.budget_months import last_day_of, month_of
from api.reports.budget_sums import read_budget_sums

_ZERO = Decimal(0)


class ReportBudgetError(Exception):
  """`code` is BUDGET_NOT_FOUND or BUDGET_OTHER_FISCAL_YEAR."""

  def __init__(self, code: str) -> None:
    super().__init__(code)
    self.code = code


class BudgetParamError(ValueError):
  """?budget_id is no id; str() is the 400's text."""


def parse_budget_param(request: Request) -> str | None:
  """parseBudgetParam: a report route's ?budget_id, None when absent or empty."""
  raw = next(iter(request.query_params.getlist("budget_id")), None)
  if not raw:
    return None
  if not is_uuid(raw):
    raise BudgetParamError("budget_id must be a budget id")
  return raw


def budget_disclosure(budget: Mapping[str, Any] | None) -> str | None:
  """budgetDisclosure: an export's line on which budget and months its Budget figures cover, or why there are none."""
  if not budget:
    return None
  if not budget["applied"]:
    return f"Budget {budget['name']}: jämförs bara för hela månader, välj ett fönster som börjar och slutar med en hel månad"
  first, last = budget["from_month"], budget["to_month"]
  return f"Budget {budget['name']}: {first if first == last else f'{first} till {last}'}"


def whole_month_window(from_date: str, to_date: str, *, period_start: str, period_end: str) -> tuple[str, str] | None:
  """wholeMonthWindow: the window's first and last month when it covers whole months."""
  if from_date != period_start and not from_date.endswith("-01"):
    return None
  if to_date not in (period_end, last_day_of(month_of(to_date))):
    return None
  return month_of(from_date), month_of(to_date)


@dataclass(slots=True)
class LoadedReportBudget:
  info: dict[str, Any]
  by_account: dict[str, Decimal] = field(default_factory=dict)
  """Account -> budget for the window, in the resultatrapport's sign (revenue positive)."""
  by_account_code: dict[str, dict[str, Decimal]] = field(default_factory=dict)
  """With group_dim: account -> code ('' untagged on it) -> budget."""
  account_names: dict[str, str] = field(default_factory=dict)
  """Names of the budgeted accounts: a budget-only row has no ledger row to name it."""


async def load_report_budget(
  session: AsyncSession,
  company_id: UUID | str,
  *,
  budget_id: str,
  fiscal_period_id: UUID | str,
  period_start: str,
  period_end: str,
  from_date: str,
  to_date: str,
  dimensions: dict[str, str] | None = None,
  group_dim: str | None = None,
) -> LoadedReportBudget:
  """loadReportBudget. `dimensions` is the report's filter: budget lines match it by containment, as journal lines do."""
  budget = (
    await session.execute(
      text("SELECT id, fiscal_period_id, name, is_default FROM budgets WHERE id = CAST(:b AS uuid) AND company_id = CAST(:c AS uuid)"),
      {"b": budget_id, "c": str(company_id)},
    )
  ).one_or_none()
  if budget is None:
    raise ReportBudgetError("BUDGET_NOT_FOUND")
  if str(budget.fiscal_period_id) != str(fiscal_period_id).lower():
    raise ReportBudgetError("BUDGET_OTHER_FISCAL_YEAR")

  window = whole_month_window(from_date, to_date, period_start=period_start, period_end=period_end)
  from_month, to_month = window or (None, None)
  loaded = LoadedReportBudget(
    {
      "budget_id": str(budget.id),
      "name": budget.name,
      "is_default": budget.is_default,
      "applied": window is not None,
      "from_month": from_month,
      "to_month": to_month,
    }
  )
  if window is None:
    return loaded

  sums = await read_budget_sums(
    session, company_id, str(budget.id), from_month=from_month, to_month=to_month, dimensions=dimensions, by_month=False, group_dim=group_dim
  )
  by_account_code: dict[str, dict[str, Decimal]] = defaultdict(dict)
  for row in sums:
    account, amount = row["account_number"], -row["amount"]
    loaded.by_account[account] = round_ore(loaded.by_account.get(account, _ZERO) + amount)
    if group_dim:
      codes, code = by_account_code[account], (row["dim_code"] or "").strip()
      codes[code] = round_ore(codes.get(code, _ZERO) + amount)
  loaded.by_account_code = dict(by_account_code)

  if loaded.by_account:
    names = await session.execute(
      text("SELECT account_number, account_name FROM chart_of_accounts WHERE company_id = CAST(:c AS uuid) AND account_number = ANY(CAST(:n AS text[]))"),
      {"c": str(company_id), "n": list(loaded.by_account)},
    )
    loaded.account_names = {row.account_number: row.account_name for row in names}
  return loaded
