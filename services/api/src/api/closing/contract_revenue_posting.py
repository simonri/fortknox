"""Books the pågående-arbeten adjustment on balansdagen (src/lib/bokslut/pagaende-arbeten/posting.ts): a year_end draft through the
posting port, committed with what it was computed from by commit_contract_revenue (one transaction; the engine draws the voucher
number, the period lock and the balance trigger apply as to every verifikat). The adjustment is the difference between the
positions compute_contract_revenue derives and what the register's own verifikat already hold on the position accounts
(contract_revenue_register_balances), so running it twice books nothing the second time, a change in an estimate books only the
change (K3 23.21), and a balance the register did not book (another provision on 2290, pågående arbeten booked by hand) is never
moved."""

from collections.abc import Mapping, Sequence
from dataclasses import asdict
from datetime import date
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import engine, posting_port
from api.bookkeeping.contract_revenue import contract_revenue_register_balances
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.mapping_version import mapping_version
from api.bookkeeping.posting_types import BusinessEventDraft
from api.bookkeeping.rows import pg_error_message
from api.bookkeeping.year_end_business_events import posting_evidence
from api.closing.contract_revenue_calculator import ContractInput, ContractRevenueAccounts, ContractRevenueResult, compute_contract_revenue
from api.closing.contract_revenue_methods import ContractRevenueMethod, contract_revenue_method_in_text
from api.money import round_ore
from api.reports import service as reports
from api.reports import vat_revenue_accounts

_ZERO = Decimal(0)


class ContractRevenueAccountError(Exception):
  code = "CONTRACT_REVENUE_ACCOUNT_INVALID"

  def __init__(self, account: str, reason: Literal["not_revenue", "vat_ruta"]) -> None:
    super().__init__(
      f"Konto {account} ingår i momsdeklarationen och kan inte ta upparbetade intäkter"
      if reason == "vat_ruta"
      else f"Konto {account} är inte ett intäktskonto (kontoklass 3)"
    )
    self.account = account
    self.reason = reason


async def assert_revenue_adjustment_account(session: AsyncSession, company_id: UUID, account: str) -> None:
  """The revenue adjustment must be a class 3 account no momsdeklaration ruta reads: upparbetad intäkt is not a supply, and on 3001
  it would change ruta 05 of the period that holds balansdagen."""
  if not account.startswith("3"):
    raise ContractRevenueAccountError(account, "not_revenue")
  dynamic = await vat_revenue_accounts.fetch_dynamic_vat_accounts(session, company_id)
  in_fixed_map = account in reports.ACCOUNT_RUTA and account not in dynamic["explicitAccounts"]
  if in_fixed_map or account in dynamic["mappingByAccount"]:
    raise ContractRevenueAccountError(account, "vat_ruta")


async def fetch_register_balances(session: AsyncSession, company_id: UUID, as_of: str) -> dict[str, Decimal]:
  """What the register's own verifikat (its bookings, their stornos and their rättelse verifikat) hold per account on a day, debit
  positive: the base the adjustment is computed from."""
  try:
    async with session.begin_nested():
      return await contract_revenue_register_balances(session, company_id, date.fromisoformat(as_of))
  except DBAPIError as error:
    raise RuntimeError(f"Kunde inte läsa registrets verifikationer: {pg_error_message(error)}") from error


async def fetch_ledger_position_balances(
  session: AsyncSession, company_id: UUID, fiscal_period_id: str, accounts: ContractRevenueAccounts
) -> dict[str, Decimal]:
  """The position accounts' whole ledger balances on balansdagen (debit positive), every posted entry included."""
  rows = (await reports.generate_trial_balance(session, company_id, fiscal_period_id, closing_entry="include"))["rows"]
  return {row["account_number"]: row["closing_debit"] - row["closing_credit"] for row in rows if row["account_number"] in accounts.positions}


def unregistered_balances(ledger: Mapping[str, Decimal], register: Mapping[str, Decimal], accounts: ContractRevenueAccounts) -> list[dict[str, Any]]:
  """What the position accounts hold beyond the register's own verifikat on balansdagen (debit positive), {account, amount}: another
  provision on 2290, pågående arbeten booked by hand or brought in with the opening balances. The adjustment leaves it as it is; the
  page shows it so the company can judge it."""
  held = [(account, round_ore(ledger.get(account, _ZERO) - register.get(account, _ZERO))) for account in accounts.positions]
  return [{"account": account, "amount": amount} for account, amount in held if amount != 0]


def contract_revenue_business_event(*, fiscal_period_id: str, period_end: str, amount: Decimal) -> BusinessEventDraft:
  """What happened, for the posting port: income from pågående arbeten recognised on balansdagen."""
  evidence = posting_evidence(link_basis_columns("user_created"))
  return {
    "kind": "ledger.accrual",
    "category": None,
    "occurredOn": period_end,
    "subject": {"type": "fiscal_period", "id": fiscal_period_id},
    "currency": "SEK",
    "amount": amount,
    "amountSek": amount,
    "evidence": evidence["evidence"],
    "pendingOperationId": evidence["pendingOperationId"],
    "mappingVersion": mapping_version("contractRevenue"),
    "jurisdiction": "SE",
  }


def booking_accounts(accounts: ContractRevenueAccounts) -> dict[str, str]:
  """The accounts under the keys contract_revenue_bookings holds them by."""
  return {
    "accruedRevenue": accounts.accrued_revenue,
    "billedInAdvance": accounts.billed_in_advance,
    "lossExpense": accounts.loss_expense,
    "lossProvision": accounts.loss_provision,
    "wipCosts": accounts.wip_costs,
    "wipCostsChange": accounts.wip_costs_change,
    "wipBilling": accounts.wip_billing,
    "revenueAdjustment": accounts.revenue_adjustment,
  }


async def book_contract_revenue_adjustment(
  session: AsyncSession,
  company_id: UUID,
  user_id: UUID,
  *,
  fiscal_period_id: str,
  period_end: str,
  method: ContractRevenueMethod,
  contracts: Sequence[ContractInput],
  accounts: ContractRevenueAccounts,
  refuse_with_issues: bool = False,
) -> tuple[ContractRevenueResult, engine.Entry | None]:
  """The result and the posted verifikat, None when the ledger already held the positions. `period_end` is balansdagen, the entry's
  date. `refuse_with_issues` books nothing while a contract has an open issue (a missing grade or value, an estimate below the
  incurred costs)."""
  await assert_revenue_adjustment_account(session, company_id, accounts.revenue_adjustment)
  balances = await fetch_register_balances(session, company_id, period_end)
  result = compute_contract_revenue(method, contracts, accounts, balances)
  if not result.lines or (refuse_with_issues and result.issues):
    return result, None

  amount = sum((line["debit_amount"] for line in result.lines), _ZERO)
  draft = await posting_port.draft_journal_entry(
    session,
    company_id,
    user_id,
    event=lambda: contract_revenue_business_event(fiscal_period_id=fiscal_period_id, period_end=period_end, amount=amount),
    input_={
      "fiscal_period_id": fiscal_period_id,
      "entry_date": period_end,
      "description": f"Pågående arbeten enligt {contract_revenue_method_in_text(method)} {period_end}",
      "source_type": "year_end",
      "lines": result.lines,
    },
  )
  # The verifikat and what it was computed from, in one transaction: the uppdrag can be stated anew for the next balansdag, the
  # booking cannot.
  booking = {
    "method": method,
    "accounts": booking_accounts(accounts),
    "contracts": [asdict(contract) for contract in contracts],
    "positions": [asdict(position) for position in result.positions],
    "targets": result.targets,
  }
  committed = await posting_port.commit_sql_posting(session, company_id, user_id, fn="commit_contract_revenue", args=[draft, booking])
  return result, committed["entry"]
