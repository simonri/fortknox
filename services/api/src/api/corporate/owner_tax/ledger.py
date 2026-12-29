"""Ledger balances of the owner loan accounts on a day, for the register's reconciliation (port of src/lib/bolaget/owner-tax/ledger.ts).
Read-only.

Each account is read as every balance outside the reports is (account_balance_through): its latest ingående balans plus what is booked
after it, posted and reversed entries both."""

from collections.abc import Iterable
from decimal import Decimal

from api.accounts import account_balance
from api.bookkeeping.fiscal_year_service import OperationContext


async def loan_account_balances(ctx: OperationContext, accounts: Iterable[str], day: str) -> dict[str, Decimal | None]:
  """Debit minus credit per account, through `day` inclusive. A failed read answers None for that account (never 0: 0 is a real balance
  claim)."""
  balances: dict[str, Decimal | None] = {}
  for account in dict.fromkeys(accounts):
    try:
      balances[account] = await account_balance.account_balance_through(ctx.session, ctx.company_id, account, day)
    except Exception as error:
      # The register shows "no balance" for the account; the reason stays findable.
      ctx.log.warning("[bolaget] owner loan account balance read failed", companyId=str(ctx.company_id), account=account, day=day, error=str(error))
      balances[account] = None
  return balances
