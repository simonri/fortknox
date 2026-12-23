"""src/lib/invoices/paid-at-issue-accounts.ts (ported early by invoicing.delta.03 and .05): the company's side of the
kontantfaktura account rule (crm#2324, is_paid_at_issue_account in paid_at_issue.py), which payment-provider accounts its
webshop stores book to, and which account an invoice made from a webshop order is paid to by default (crm#2323)."""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices.paid_at_issue import is_paid_at_issue_account
from api.webshop_orders.booking_lines import resolve_payment_account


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


async def paid_at_issue_order_account(session: AsyncSession, company_id: UUID | str, invoice_id: UUID | str) -> str | None:
  """paidAtIssueOrderAccount: the account a kontantfaktura for this invoice is paid to by default, when the invoice was
  made from a paid webshop order (webshop_orders.invoice_id): the account the order's store books its payment method to,
  the one Bokför would debit for the same order (1686 when the method has no mapping). None when the invoice is not from
  an order, the order is unpaid, or the store marks the method Faktureras (the customer pays the invoice later)."""
  order = (
    (
      await session.execute(
        text("""SELECT platform, store_scope, payment_method, is_paid FROM webshop_orders
            WHERE company_id = CAST(:c AS uuid) AND invoice_id = CAST(:i AS uuid) AND row_type = 'order' LIMIT 1"""),
        {"c": str(company_id), "i": str(invoice_id)},
      )
    )
    .mappings()
    .first()
  )
  if order is None or not order["is_paid"]:
    return None
  settings = (
    (
      await session.execute(
        text(
          "SELECT payment_method_account_map FROM webshop_store_settings WHERE company_id = CAST(:c AS uuid) AND platform = :platform AND store_scope = :scope"
        ),
        {"c": str(company_id), "platform": order["platform"], "scope": order["store_scope"]},
      )
    )
    .mappings()
    .first()
  )
  resolved = resolve_payment_account(order, settings)
  return None if resolved["invoiceMode"] else resolved["account"]
