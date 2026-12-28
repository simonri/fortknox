"""The income-tax bridge of the kassaflödesanalys (port of src/lib/reports/cash-flow-tax.ts)."""

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.bas_data.result_accounts import is_arets_resultat_account
from api.bookkeeping.entry_lines import fetch_entry_lines
from api.money import round_ore
from api.reports.cash_flow_evidence import CashFlowEntryScope, line_net, scope_cash_flow_entries

# Current income tax, prior-year adjustments and refunds included. Deferred tax (894x) has no payment effect, and any other 89xx
# needs a classification of its own.
_CURRENT_TAX_EXPENSE = ("891", "892", "893")
# Foreign income tax BAS places in rörelsekostnader (K3 29.2 counts it as income tax): added back before the tax line.
_OPERATING_INCOME_TAX_EXPENSE = frozenset({"6996", "6997"})
_CURRENT_TAX_BALANCE = frozenset({"1640", "2510", "2512", "2517", "2518"})
_OTHER_TAX_BALANCE = frozenset({"2513", "2514", "2515"})
_OTHER_TAX_EXPENSE = frozenset({"5191", "7533", "7550"})
_OTHER_TAX = _OTHER_TAX_BALANCE | _OTHER_TAX_EXPENSE
_GENERIC_TAX_DEBT = "2510"
_ZERO = Decimal(0)

type Row = Mapping[str, Any]
"""A trial balance row or a journal line."""


@dataclass(frozen=True, slots=True)
class CashFlowTaxBridge:
  paid_income_tax: Decimal
  other_tax_liability_change: Decimal
  expense_in_operating_profit: Decimal


class CashFlowTaxAllocationError(Exception):
  code = "CASH_FLOW_TAX_ALLOCATION_REQUIRED"

  def __init__(self) -> None:
    super().__init__("Income tax cannot be separated from other taxes in these postings")


def _is_current_tax_expense(account: str) -> bool:
  return account.startswith(_CURRENT_TAX_EXPENSE) or account in _OPERATING_INCOME_TAX_EXPENSE


def _is_tax_of_the_year(account: str) -> bool:
  """89xx without deferred tax and årets resultat: current tax, or an account the bridge refuses."""
  return account.startswith("89") and not account.startswith("894") and not is_arets_resultat_account(account)


def is_cash_flow_tax_bridge_account(account: str) -> bool:
  """isCashFlowTaxBridgeAccount: the accounts whose whole movement calculate_cash_flow_tax answers for, so the statement places
  them nowhere else."""
  return account in _CURRENT_TAX_BALANCE or account in _OTHER_TAX_BALANCE or _is_tax_of_the_year(account)


async def _non_income_tax_transfer(session: AsyncSession, company_id: UUID | str, fiscal_period_id: str, scope: CashFlowEntryScope) -> Decimal:
  """nonIncomeTaxTransfer: what moved between the generic 2510 and the pension/property tax accounts, which is not income tax
  and which balance totals cannot tell. Mixed with a settlement on 2510 the payment's income-tax share is unknown: refused,
  not guessed."""
  lines = await fetch_entry_lines(
    session,
    attach_entries_as=None,
    line_columns="account_number, debit_amount, credit_amount",
    filter_entries=lambda query: scope_cash_flow_entries(query, company_id, fiscal_period_id, scope),
  )
  entries: dict[str, list[Row]] = defaultdict(list)
  for line in lines:
    if line["debit_amount"] or line["credit_amount"]:
      entries[line["journal_entry_id"]].append(line)

  transfer = _ZERO
  has_other_tax_transfer = has_generic_settlement = False
  for group in entries.values():
    accounts = {line["account_number"] for line in group}
    if _GENERIC_TAX_DEBT not in accounts:
      continue
    only_tax = all(a in _CURRENT_TAX_BALANCE or a in _OTHER_TAX or _is_current_tax_expense(a) for a in accounts)
    other_movement = _movement(group, _OTHER_TAX)
    if accounts.isdisjoint(_OTHER_TAX):
      has_generic_settlement = has_generic_settlement or not only_tax
    elif only_tax:
      has_other_tax_transfer = True
      transfer += other_movement
    else:
      # Separately booked debts of both kinds may be paid in one voucher: same direction, against bank or skattekonto.
      settles_both = _movement(group, _CURRENT_TAX_BALANCE) * other_movement > 0 and all(
        a in _CURRENT_TAX_BALANCE or a in _OTHER_TAX_BALANCE or a == "1630" or a.startswith("19") for a in accounts
      )
      if not settles_both:
        raise CashFlowTaxAllocationError
      has_generic_settlement = True
  if has_other_tax_transfer and has_generic_settlement:
    raise CashFlowTaxAllocationError
  return round_ore(transfer)


def _movement(lines: Iterable[Row], accounts: frozenset[str]) -> Decimal:
  return sum((line_net(line) for line in lines if line["account_number"] in accounts), _ZERO)


async def calculate_cash_flow_tax(
  session: AsyncSession, company_id: UUID | str, fiscal_period_id: str, scope: CashFlowEntryScope, rows: Sequence[Row]
) -> CashFlowTaxBridge:
  """calculateCashFlowTax: the current tax expense less the debit-side change in tax debts, prepayments and receivables. `rows`
  and `scope` describe the same entries."""
  expense = operating_expense = income_tax_delta = other_tax_delta = _ZERO
  for row in rows:
    account = row["account_number"]
    movement = row["period_debit"] - row["period_credit"]
    if _is_current_tax_expense(account):
      expense -= movement
    elif _is_tax_of_the_year(account) and round_ore(movement) != 0:
      raise CashFlowTaxAllocationError
    if account in _OPERATING_INCOME_TAX_EXPENSE:
      operating_expense += movement
    delta = row["closing_debit"] - row["closing_credit"] - row["opening_debit"] + row["opening_credit"]
    if account in _CURRENT_TAX_BALANCE:
      income_tax_delta += delta
    if account in _OTHER_TAX_BALANCE:
      other_tax_delta += delta

  active = {row["account_number"] for row in rows if row["period_debit"] != 0 or row["period_credit"] != 0}
  transferred = _ZERO
  if _GENERIC_TAX_DEBT in active and not active.isdisjoint(_OTHER_TAX):
    transferred = await _non_income_tax_transfer(session, company_id, fiscal_period_id, scope)
  return CashFlowTaxBridge(
    paid_income_tax=round_ore(expense - income_tax_delta - transferred),
    other_tax_liability_change=round_ore(transferred - other_tax_delta),
    expense_in_operating_profit=round_ore(operating_expense),
  )
