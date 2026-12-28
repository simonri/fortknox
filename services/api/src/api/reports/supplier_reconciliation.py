"""The leverantörsreskontra against account 2440 at the end of a fiscal year (port of
src/lib/reports/supplier-reconciliation.ts)."""

from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.money import js_round2
from api.reports import ledgers
from api.reports.reskontra_balance_date import reskontra_balance_date
from api.reports.trial_balance import closing_balance_of


async def generate_supplier_reconciliation(session: AsyncSession, company_id: UUID | str, fiscal_period_id: str) -> dict[str, Any]:
  """generateReconciliation: {supplier_ledger_total, as_of_date, account_2440_balance, difference, is_reconciled,
  unconverted_fx_count}.

  The ledger as of the year's last day (the live register while the year runs, `as_of_date` None) against the UB of 2440,
  ingående balans included, as the balance sheet reads it, credit minus debit: the open invoices are every open invoice of the
  register, whatever year it was booked in (crm#1296).

  Conversion uses each invoice's stored rate, what was originally posted to 2440, so the report diverges from the ledger once
  partial payments settle at another rate (the delta is booked on 3960/7960)."""
  as_of_date = await reskontra_balance_date(session, company_id, fiscal_period_id)
  ledger = await ledgers.generate_supplier_ledger(session, company_id, as_of_date, strict=True)
  payable = resolve_account_role(PINNED_JURISDICTION, "accounts_payable")
  balance = Decimal(0) - await closing_balance_of(session, company_id, fiscal_period_id, [payable])
  difference = js_round2(ledger["total_outstanding"] - balance)
  return {
    "supplier_ledger_total": ledger["total_outstanding"],
    "as_of_date": as_of_date,
    "account_2440_balance": js_round2(balance),
    "difference": difference,
    # BFL 5 kap requires the reconciliation to cover all affärshändelser: with a row left out for a missing rate it is
    # incomplete by construction and must not be stamped Avstämd.
    "is_reconciled": abs(difference) < Decimal("0.01") and ledger["unconverted_fx_count"] == 0,
    "unconverted_fx_count": ledger["unconverted_fx_count"],
  }
