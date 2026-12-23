"""src/lib/invoices/paid-at-issue-accounts.ts, in part (ported early by invoicing.delta.03): the company's side of the
kontantfaktura account rule (crm#2324, is_paid_at_issue_account in paid_at_issue.py), which payment-provider accounts its
webshop stores book to. paidAtIssueOrderAccount, the account an invoice made from a webshop order is paid to by default,
comes with invoicing.api.25: it reads webshops' resolvePaymentAccount."""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices.paid_at_issue import is_paid_at_issue_account


async def load_paid_at_issue_provider_accounts(session: AsyncSession, company_id: UUID | str) -> list[str]:
  """loadPaidAtIssueProviderAccounts: every account one of the company's webshop stores books a payment method to
  (webshop_store_settings.payment_method_account_map, mode 'book'), sorted, once each. Raises when the read fails, so a
  door refuses instead of guessing."""
  rows = (
    await session.execute(text("SELECT payment_method_account_map FROM webshop_store_settings WHERE company_id = CAST(:c AS uuid)"), {"c": str(company_id)})
  ).scalars()
  accounts: set[str] = set()
  for account_map in rows:
    for policy in (account_map or {}).values():
      if isinstance(policy, dict) and policy.get("mode") == "book" and isinstance(policy.get("account"), str):
        accounts.add(policy["account"])
  return sorted(accounts)


async def paid_at_issue_account_refusal(session: AsyncSession, company_id: UUID | str, account_number: str) -> dict[str, Any] | None:
  """paidAtIssueAccountRefusal: None when a kontantfaktura may be paid to this account, else the refusal's details
  (INVOICE_PAID_AT_ISSUE_ACCOUNT_NOT_ALLOWED). The stores are read only for an account outside 19xx and 1686."""
  if is_paid_at_issue_account(account_number):
    return None
  provider_accounts = await load_paid_at_issue_provider_accounts(session, company_id)
  if is_paid_at_issue_account(account_number, provider_accounts):
    return None
  return {"account_number": account_number, "provider_accounts": provider_accounts}
