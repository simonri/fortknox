"""The trial balance (saldobalans) of a fiscal period or a date range inside one (port of src/lib/reports/trial-balance.ts).

IB, period movements and UB per account (BFNAR 2013:2). With `from_date` / `to_date`, which must lie inside the period, the
IB rolls forward from period_start to the day before from_date and the activity is limited to the range.

With `dimensions` ({"6": "P001"}, AND across keys) both reads filter by containment, so the result is a PARTIAL view:
callers use the filter only for P&L-style reports, never for a balance sheet or a statutory report.
"""

from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.entry_lines import EntryLinesQuery
from api.bookkeeping.trial_balance_aggregates import get_trial_balance_aggregates
from api.closing import year_end_entries as closing
from api.common.db_error import db_error
from api.money import round_ore
from api.reports.opening_balances import AccountSums, add_activity, get_opening_balances
from api.sie.opening_balance_unlinked import find_unlinked_opening_balance

_ZERO = Decimal(0)

ClosingEntryMode = Literal["include", "exclude-final", "exclude-all-year-end"]
"""How a caller treats the year-end closing entries, with no default on purpose: picking wrong is silent. A resultatavslut
posts the mirror image of every P&L account into 2099 inside the same period, so a caller that sums classes 3-8 and forgets
to leave it out reads ZERO across the board while the balance sheet still ties out.

- include: every entry. Balance sheets (2099 must carry årets resultat), the year-end engine, archives and diagnostics.
- exclude-final: only the entries that moved the year's result into equity (result_closing_entry_ids). Statutory annual
  reports: skatt, avskrivningar and bokslutsdispositioner also carry source_type 'year_end' and belong on the form.
- exclude-all-year-end: every 'year_end' entry with its storno/correction chain, and a resultatavslut booked in a previous
  system or by hand (year_end_chain_entry_ids). The operational reports' convention: pre-bokslut activity only."""


class TrialBalanceRow(TypedDict):
  account_number: str
  account_name: str
  account_class: int | None
  opening_debit: Decimal
  opening_credit: Decimal
  period_debit: Decimal
  period_credit: Decimal
  closing_debit: Decimal
  closing_credit: Decimal


async def fetch_year_end_entry_ids(session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str) -> list[str]:
  """fetchYearEndEntryIds: the entries of one period 'exclude-all-year-end' leaves out, for a path that reads journal lines
  itself."""
  try:
    return [str(i) for i in await closing.year_end_chain_entry_ids(session, company_id, fiscal_period_id)]
  except DBAPIError as error:
    raise db_error(error, "year_end_chain_entry_ids failed") from error


def exclude_year_end_chain(query: EntryLinesQuery, year_end_entry_ids: Sequence[str]) -> EntryLinesQuery:
  """excludeYearEndChain: 'exclude-all-year-end' as a filter on a journal_entries query."""
  if not year_end_entry_ids:
    return query
  return query.where("NOT (id = ANY(CAST(:year_end_entry_ids AS uuid[])))", year_end_entry_ids=list(year_end_entry_ids))


async def fetch_trial_balance_chart(session: AsyncSession, company_id: UUID | str) -> list[dict[str, Any]]:
  """fetchTrialBalanceChart: the company's chart as the balance reads it for row labels. A report that builds several
  balances reads it once and passes it as `chart`."""
  rows = await session.execute(
    text("SELECT account_number, account_name, account_class FROM chart_of_accounts WHERE company_id = CAST(:c AS uuid) ORDER BY account_number"),
    {"c": str(company_id)},
  )
  return [dict(row) for row in rows.mappings()]


async def _period_activity(
  session: AsyncSession,
  company_id: UUID | str,
  fiscal_period_id: UUID | str,
  closing_entry: ClosingEntryMode,
  from_date: str | None,
  to_date: str | None,
  ob_entry_id: str | None,
  dimensions: Mapping[str, str] | None,
) -> dict[str, AccountSums]:
  """`rollforward`: activity in [period_start, from_date), folded into the IB by the caller; `period`: activity in the range."""
  activity: dict[str, AccountSums] = {"rollforward": {}, "period": {}}
  try:
    rows = await get_trial_balance_aggregates(
      session,
      company_id,
      fiscal_period_id,
      closing_entry,
      date.fromisoformat(from_date) if from_date else None,
      date.fromisoformat(to_date) if to_date else None,
      ob_entry_id,
      dimensions,
    )
  except DBAPIError as error:
    raise db_error(error, "get_trial_balance_aggregates failed") from error
  for row in rows:
    add_activity(activity[row["bucket"]], row["account_number"], row["debit"], row["credit"])
  return activity


async def generate_trial_balance(
  session: AsyncSession,
  company_id: UUID | str,
  fiscal_period_id: UUID | str,
  *,
  closing_entry: ClosingEntryMode,
  from_date: str | None = None,
  to_date: str | None = None,
  dimensions: dict[str, str] | None = None,
  chart: Iterable[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
  """generateTrialBalance: {rows, totalDebit, totalCredit, isBalanced}. `chart` only labels the rows: the amounts never
  depend on it."""
  balance = await generate_trial_balance_with_year_opening(
    session, company_id, fiscal_period_id, closing_entry=closing_entry, from_date=from_date, to_date=to_date, dimensions=dimensions, chart=chart
  )
  # yearOpening stays off this result: the Saldobalans route, the v1 API and the MCP tool serialize it whole.
  return {key: value for key, value in balance.items() if key != "yearOpening"}


async def generate_trial_balance_with_year_opening(
  session: AsyncSession,
  company_id: UUID | str,
  fiscal_period_id: UUID | str,
  *,
  closing_entry: ClosingEntryMode,
  from_date: str | None = None,
  to_date: str | None = None,
  dimensions: dict[str, str] | None = None,
  chart: Iterable[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
  """generateTrialBalanceWithYearOpening: the trial balance plus `yearOpening`, the year's IB per account on period_start,
  before the activity up to from_date rolls into the rows' opening columns."""
  period = (
    (
      await session.execute(
        text("""
          SELECT period_start, period_end, opening_balance_entry_id, closing_entry_id, is_closed, closed_externally
          FROM fiscal_periods WHERE id = CAST(:p AS uuid) AND company_id = CAST(:c AS uuid)
        """),
        {"p": str(fiscal_period_id), "c": str(company_id)},
      )
    )
    .mappings()
    .one_or_none()
  )
  if closing_entry == "exclude-final" and period and period["is_closed"] is True and not period["closing_entry_id"] and period["closed_externally"] is not True:
    # A closed period without the link is ambiguous: fail instead of silently understating the statutory report.
    raise RuntimeError("Closed fiscal period is missing closing_entry_id; statutory pre-closing balances cannot be generated safely")
  accounts = await fetch_trial_balance_chart(session, company_id) if chart is None else chart

  unlinked = None
  if period and not period["opening_balance_entry_id"]:
    unlinked = await find_unlinked_opening_balance(session, company_id, period["period_start"].isoformat())
  opening = await get_opening_balances(session, company_id, period, dimensions=dimensions or None, unlinked=unlinked)
  activity = await _period_activity(session, company_id, fiscal_period_id, closing_entry, from_date, to_date, opening["obEntryId"], dimensions or None)

  # The rows open at from_date: a copy of the year's IB with the roll-forward folded in.
  year_opening: AccountSums = opening["balances"]
  opening_balances: AccountSums = {}
  for source in (year_opening, activity["rollforward"]):
    for account_number, sums in source.items():
      add_activity(opening_balances, account_number, sums["debit"], sums["credit"])

  if not activity["period"] and not opening_balances:
    return {"rows": [], "totalDebit": _ZERO, "totalCredit": _ZERO, "isBalanced": True, "yearOpening": year_opening}

  account_map = {a["account_number"]: {"name": a["account_name"], "class": a["account_class"]} for a in accounts}
  rows = build_trial_balance_rows(opening_balances, activity["period"], account_map)
  total_debit = round_ore(sum((r["closing_debit"] for r in rows), _ZERO))
  total_credit = round_ore(sum((r["closing_credit"] for r in rows), _ZERO))
  return {
    "rows": rows,
    "totalDebit": total_debit,
    "totalCredit": total_credit,
    "isBalanced": abs(total_debit - total_credit) < Decimal("0.01"),
    "yearOpening": year_opening,
  }


async def closing_balance_of(session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str, account_numbers: Collection[str]) -> Decimal:
  """closingBalanceOf: the UB (debit minus credit) of a set of accounts, read exactly as the balance sheet reads it, the
  ingående balans in it however the year got one (crm#1296). Accounts without IB or activity contribute 0."""
  balance = await generate_trial_balance(session, company_id, fiscal_period_id, closing_entry="include", chart=[])
  wanted = set(account_numbers)
  return round_ore(sum((r["closing_debit"] - r["closing_credit"] for r in balance["rows"] if r["account_number"] in wanted), _ZERO))


def _class_of(account_number: str) -> int:
  """`parseInt(accountNumber[0]) || 0`."""
  return int(account_number[0]) if account_number[:1] in tuple("0123456789") else 0


def build_trial_balance_rows(
  opening_balances: Mapping[str, Mapping[str, Any]], period_balances: Mapping[str, Mapping[str, Any]], account_map: Mapping[str, Mapping[str, Any]]
) -> list[TrialBalanceRow]:
  """buildTrialBalanceRows: the one row builder, shared with the KPI reports: the merged account set, `Konto <n>` and the
  first digit as class for an account missing from the chart ({name, class} per number), öre rounding on all six amounts
  (IB + period = UB), sorted by account number."""
  none = {"debit": _ZERO, "credit": _ZERO}
  rows: list[TrialBalanceRow] = []
  for account_number in sorted({*opening_balances, *period_balances}):
    opening, period = opening_balances.get(account_number, none), period_balances.get(account_number, none)
    account = account_map.get(account_number) or {"name": f"Konto {account_number}", "class": _class_of(account_number)}
    rows.append(
      {
        "account_number": account_number,
        "account_name": account["name"],
        "account_class": account["class"],
        "opening_debit": round_ore(opening["debit"]),
        "opening_credit": round_ore(opening["credit"]),
        "period_debit": round_ore(period["debit"]),
        "period_credit": round_ore(period["credit"]),
        "closing_debit": round_ore(opening["debit"] + period["debit"]),
        "closing_credit": round_ore(opening["credit"] + period["credit"]),
      }
    )
  return rows
