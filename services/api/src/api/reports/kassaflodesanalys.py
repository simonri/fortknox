"""The kassaflödesanalys, indirect method (port of src/lib/reports/kassaflodesanalys.ts): the summary sections the K3
årsredovisning prints, reconciled against 19xx, and the K3 chapter 7 `statement` with the year before.

Every trial balance account is in exactly one bucket, one outside every range in ovriga_poster and named, so the sections add up
to the change in 19xx by construction. The scope is the statutory one ('exclude-final'): the bokslut entries included, only the
resultatavslut left out, as the årsredovisning's resultaträkning reads.
"""

import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, NamedTuple
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.bas_data.result_accounts import is_arets_resultat_account
from api.bookkeeping.period_service import resolve_previous_fiscal_period
from api.closing import year_end_entries as closing
from api.money import round_ore
from api.reports import kassaflodesanalys_statement as statement
from api.reports.cash_flow_evidence import CashFlowEntryScope, fetch_voucher_movements
from api.reports.cash_flow_tax import CashFlowTaxBridge, calculate_cash_flow_tax, is_cash_flow_tax_bridge_account
from api.reports.repository import ReportRepository
from api.reports.trial_balance import generate_trial_balance

log = structlog.get_logger()

type Row = Mapping[str, Any]
_ZERO = Decimal(0)

# The first rule that matches decides.
_BALANCE: statement.Rules = (
  (("10", "11", "12", "13"), "anlaggningar"),
  (("14",), "varulager"),
  # 1690: an emission booked before it is paid nets to zero.
  (("169", "2081", "2082", "2083", "2084", "2087", "2097"), "nyemission"),
  (("15", "16", "17"), "fordringar"),
  (("18",), "placeringar"),
  (("2093",), "tillskott"),
  (("20", "2898"), "eget_kapital"),
  (("23", "241", "248", "284"), "lan"),
  (("24", "26", "27", "28", "29"), "skulder"),
)
# Result accounts whose amount is no operating cash: off löpande and onto the section holding the balance sheet side.
_NON_CASH: statement.Rules = (
  (("78",), "avskrivningar"),
  (("771", "772", "773", "776", "777", "778"), "fixed_assets"),  # Nedskrivningar and återföringar.
  (("397", "797", "802", "812", "822"), "fixed_assets"),  # Results on disposals.
  (("803", "813", "824"), "fixed_assets"),  # Resultatandelar from handelsbolag.
  (("807", "808", "817", "818", "827", "828", "829"), "fixed_assets"),  # Nedskrivningar and fair value.
  (("832", "835", "837", "838"), "short_term"),
)


def _classify(account: str) -> str:
  if account.startswith("19"):
    return "cash"
  if is_cash_flow_tax_bridge_account(account):
    return "tax"
  if account.startswith(("882", "883")):
    return "koncernbidrag"
  # Bokslutsdispositioner against obeskattade reserver, avsättningar against their expense, deferred tax against 2240/1370.
  if account.startswith(("88", "894", "21", "22", "137")):
    return "ej_kassaflode"
  if is_arets_resultat_account(account):
    return "eget_kapital"
  if re.match(r"[3-8]", account):
    return "resultat"
  return statement.first_match(account, _BALANCE) or "ovrigt"


class _Year(NamedTuple):
  rows: Sequence[Row]
  tax: CashFlowTaxBridge
  scope: CashFlowEntryScope


async def _load_year(session: AsyncSession, company_id: UUID | str, period: Mapping[str, Any]) -> _Year:
  balance = await generate_trial_balance(session, company_id, period["id"], closing_entry="exclude-final")
  excluded = [str(i) for i in await closing.result_closing_entry_ids(session, company_id, period["id"])]
  scope = CashFlowEntryScope(period["opening_balance_entry_id"], excluded)
  return _Year(balance["rows"], await calculate_cash_flow_tax(session, company_id, period["id"], scope, balance["rows"]), scope)


async def _statement_year(
  session: AsyncSession, company_id: UUID | str, period: Mapping[str, Any], year: _Year, definition: statement.Definition
) -> dict[str, Any]:
  vouchers = None
  if statement.needs_voucher_evidence(year.rows, definition):
    vouchers = await fetch_voucher_movements(session, company_id, period["id"], year.scope)
  return statement.build_kassaflodesanalys_year(
    period_start=period["period_start"], period_end=period["period_end"], rows=year.rows, tax=year.tax, vouchers=vouchers, definition=definition
  )


async def _previous_year(
  session: AsyncSession, company_id: UUID | str, current: Mapping[str, Any], definition: statement.Definition
) -> tuple[dict[str, Any] | None, str]:
  """buildPreviousYear: the comparative year and its previous_status. One that cannot be built leaves the column out, never the
  report."""
  try:
    async with session.begin_nested():
      period = await resolve_previous_fiscal_period(session, company_id, current)
      if period is None:
        return None, "no_previous_period"
      year = await _load_year(session, company_id, period)
      if not statement.has_period_activity(year.rows):
        return None, "no_activity"
      return await _statement_year(session, company_id, period, year, definition), "included"
  except Exception as error:
    log.warning("previous-year kassaflödesanalys unavailable", companyId=str(company_id), fiscalPeriodId=current["id"], error=str(error))
    return None, "unavailable"


async def generate_kassaflodesanalys(session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str) -> dict[str, Any]:
  """generateKassaflodesanalys: the summary sections, the shape the K3 årsredovisning reads. Raises CashFlowTaxAllocationError when
  income tax cannot be told from other taxes."""
  return await generate_kassaflodesanalys_with_statement(session, company_id, fiscal_period_id)


async def generate_kassaflodesanalys_with_statement(
  session: AsyncSession,
  company_id: UUID | str,
  fiscal_period_id: UUID | str,
  *,
  include_previous_year: bool = False,
  extra_likvida_medel_accounts: Sequence[str] = (),
) -> dict[str, Any]:
  """generateKassaflodesanalysWithStatement: the summary sections and the K3 `statement`, whose previous_status says what the
  comparison column shows. `extra_likvida_medel_accounts` are account prefixes outside 19xx that qualify (K3 7.4 c, 38.16)."""
  period = await ReportRepository(session).fiscal_period(company_id, str(fiscal_period_id))
  if period is None:
    raise LookupError("Cannot coerce the result to a single JSON object")
  year = await _load_year(session, company_id, period)
  definition = statement.likvida_medel_definition(period["period_start"], extra_likvida_medel_accounts)
  current = await _statement_year(session, company_id, period, year, definition)
  previous, status = await _previous_year(session, company_id, period, definition) if include_previous_year else (None, "not_requested")
  return {
    **_sections(period, year.rows, year.tax),
    "statement": {"method": "indirect", "current": current, "previous": previous, "previous_status": status},
  }


def _sections(period: Mapping[str, Any], rows: Sequence[Row], tax: CashFlowTaxBridge) -> dict[str, Any]:
  cash_in: dict[str, Decimal] = defaultdict(Decimal)
  non_cash: dict[str, Decimal] = defaultdict(Decimal)
  acquired: dict[str, Decimal] = defaultdict(Decimal)
  unclassified: list[str] = []
  for row in rows:
    account = row["account_number"]
    delta = statement.debit_side_delta(row)
    bucket = _classify(account)
    cash_in[bucket] -= delta
    if bucket == "resultat" and (kind := statement.first_match(account, _NON_CASH)):
      non_cash[kind] += delta
    elif bucket == "anlaggningar" and not statement.is_accumulated_contra(account):
      # An asset account that grew. Pågående and förskott count net: moving a finished project is no second acquisition.
      if delta > 0 or re.match(r"1[012]8", account):
        acquired[account[:2]] += delta
    elif bucket == "ovrigt" and round_ore(delta) != 0:
      unclassified.append(account)

  operating = _with_total(
    {
      "resultat_efter_finansiella_poster": cash_in["resultat"],
      "avskrivningar": non_cash["avskrivningar"],
      "ovriga_ej_kassaflodesposter": tax.expense_in_operating_profit + cash_in["ej_kassaflode"] + non_cash["fixed_assets"] + non_cash["short_term"],
      "delta_kortfristiga_fordringar": cash_in["fordringar"],
      "delta_varulager": cash_in["varulager"],
      "delta_kortfristiga_skulder": cash_in["skulder"] + tax.other_tax_liability_change,
      "skatt_betald": tax.paid_income_tax,
      "koncernbidrag": cash_in["koncernbidrag"],
      "ovriga_poster": cash_in["ovrigt"],
    }
  )
  fixed_assets = round_ore(cash_in["anlaggningar"] - non_cash["avskrivningar"] - non_cash["fixed_assets"])
  proceeds = max(_ZERO, fixed_assets + round_ore(sum((max(_ZERO, amount) for amount in acquired.values()), _ZERO)))
  investing = _with_total(
    {
      "forvarv_anlaggningar": fixed_assets - proceeds,
      "avyttring_anlaggningar": proceeds,
      "kortfristiga_placeringar": cash_in["placeringar"] - non_cash["short_term"],
    }
  )
  financing = _with_total(
    {
      "delta_lan": cash_in["lan"],
      "utdelningar": cash_in["eget_kapital"],
      "nyemission": cash_in["nyemission"],
      "erhallna_aktieagartillskott": cash_in["tillskott"],
    }
  )
  total = round_ore(operating["total"] + investing["total"] + financing["total"])
  cash = [row for row in rows if _classify(row["account_number"]) == "cash"]
  opening, closed = (round_ore(sum((row[f"{side}_debit"] - row[f"{side}_credit"] for row in cash), _ZERO)) for side in ("opening", "closing"))
  return {
    "fiscal_period_id": period["id"],
    "period_start": period["period_start"],
    "period_end": period["period_end"],
    "lopande": operating,
    "investerings": investing,
    "finansierings": financing,
    "total_cash_flow": total,
    "unclassified_accounts": sorted(unclassified),
    "reconciliation": {
      "opening_cash_1xxx": opening,
      "closing_cash_1xxx": closed,
      **statement.reconciliation(round_ore(closed - opening), total),
    },
  }


def _with_total(lines: Mapping[str, Decimal]) -> dict[str, Decimal]:
  rounded = {key: round_ore(amount) for key, amount in lines.items()}
  return {**rounded, "total": round_ore(sum(rounded.values(), _ZERO))}
