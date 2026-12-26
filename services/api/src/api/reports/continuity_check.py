"""Does a räkenskapsår open on what the year before closed on? (port of src/lib/reports/continuity-check.ts)

Compares through the reports' own data paths, generate_trial_balance for the UB and get_opening_balances for the IB, so a
passing check proves the reports are consistent."""

from decimal import Decimal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.period_service import resolve_previous_fiscal_period
from api.common.shared_types import ContinuityCheckResult, ContinuityDiscrepancy
from api.companies.entity_type import resolve_company_entity_type, result_closing_accounts
from api.money import ORE_TOLERANCE, round_ore
from api.reports.balance_sheet import computed_result
from api.reports.opening_balances import get_opening_balances
from api.reports.repository import ReportRepository
from api.reports.trial_balance import generate_trial_balance

_ZERO = Decimal(0)


async def validate_balance_continuity(session: AsyncSession, company_id: UUID | str, fiscal_period_id: str) -> ContinuityCheckResult:
  """validateBalanceContinuity: the period's IB against the previous period's UB for every balance account (class 1-2), the
  previous year read as closed. The first year has nothing to compare against and is valid."""
  period = await ReportRepository(session).fiscal_period(company_id, str(fiscal_period_id))
  if period is None:
    raise LookupError("Fiscal period not found")
  previous = await resolve_previous_fiscal_period(session, company_id, period)
  if previous is None:
    return {"valid": True, "period_name": period["name"], "previous_period_name": None, "discrepancies": [], "checked_accounts": 0}

  # As posted: the booked resultatavslut is part of the UB.
  rows = (await generate_trial_balance(session, company_id, previous["id"], closing_entry="include"))["rows"]
  closing_balances: dict[str, Decimal] = {}
  names: dict[str, str] = {}
  for row in rows:
    net = round_ore(row["closing_debit"] - row["closing_credit"])
    if row["account_class"] in (1, 2) and abs(net) >= ORE_TOLERANCE:
      closing_balances[row["account_number"]] = net
      names[row["account_number"]] = row["account_name"]

  # A year that ended without a booked resultatavslut is carried into the next IB on the form's closing account, which then opens
  # on its UB plus the result still on the result accounts: 0 once the year is closed.
  untransferred = computed_result(rows)
  if abs(untransferred) >= ORE_TOLERANCE:
    form = result_closing_accounts(await resolve_company_entity_type(session, company_id))
    account = str(form["closing"])
    net = round_ore(closing_balances.pop(account, _ZERO) - untransferred)
    if abs(net) >= ORE_TOLERANCE:
      closing_balances[account] = net
      names.setdefault(account, str(form["closingName"]))
    else:
      names.pop(account, None)

  opening = (await get_opening_balances(session, company_id, period))["balances"]
  opening_balances: dict[str, Decimal] = {}
  for account, sums in opening.items():
    net = round_ore(sums["debit"] - sums["credit"])
    if account[0] in "12" and abs(net) >= ORE_TOLERANCE:
      opening_balances[account] = net

  accounts = sorted(closing_balances.keys() | opening_balances.keys())
  discrepancies: list[ContinuityDiscrepancy] = []
  for account in accounts:
    previous_ub, current_ib = closing_balances.get(account, _ZERO), opening_balances.get(account, _ZERO)
    difference = round_ore(previous_ub - current_ib)
    if abs(difference) > ORE_TOLERANCE:
      discrepancies.append(
        {
          "account_number": account,
          "account_name": names.get(account, f"Konto {account}"),
          "previous_ub_net": previous_ub,
          "current_ib_net": current_ib,
          "difference": difference,
        }
      )
  return {
    "valid": not discrepancies,
    "period_name": period["name"],
    "previous_period_name": previous["name"],
    "discrepancies": discrepancies,
    "checked_accounts": len(accounts),
  }
