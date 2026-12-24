"""The company's accounts as a bank payment sees them (port of src/lib/payments/orders/payment-accounts.ts, ported early by
banking.api.14): whether a payment can leave from each (order_debtor.resolve_debtor) and in which account context it would be made
(payment_account_context), which decides whether the company's verification stands in the way (order_readiness).

No provider registry here: the worklist reads it too."""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.transactions.payments.order_debtor import debtor_connection, payment_account_context, resolve_debtor

# A payment file is paid from a bank account; a company card never pays one (it carries no IBAN either, so this is defense in depth).
_ACCOUNTS = text("""
  SELECT ca.id, ca.name, ca.ledger_account, ca.iban, ca.currency, ca.enabled, ca.is_primary, ca.bank_connection_id,
         bc.bank_name AS connection_bank_name, bc.bic AS connection_bic, bc.affiliated_aspsp_id, bc.psu_type
    FROM cash_accounts ca
    LEFT JOIN bank_connections bc ON bc.id = ca.bank_connection_id AND bc.company_id = ca.company_id
   WHERE ca.company_id = :c AND ca.kind = 'bank'
   ORDER BY ca.ledger_account
""")


async def read_payment_accounts(session: AsyncSession, company_id: UUID | str) -> list[dict[str, Any]]:
  """readPaymentAccounts: PayableAccount rows `{id, name, ledger_account, iban, bank_name, payable, reason, account_context,
  is_primary}`. bank_name is the bank behind the account as its connection reports it; reason is resolve_debtor's, None when payable;
  is_primary marks the account a skattekonto inbetalning is booked against, so its payment dialog opens on it. A failed read raises."""
  async with session.begin_nested():
    rows = [pg_row(row) for row in (await session.execute(_ACCOUNTS, {"c": company_id})).mappings()]
  accounts = []
  for row in rows:
    connection = debtor_connection(row)
    debtor = resolve_debtor(row, connection)
    accounts.append(
      {
        "id": row["id"],
        "name": row["name"],
        "ledger_account": row["ledger_account"],
        "iban": row["iban"],
        "bank_name": row["connection_bank_name"],
        "payable": debtor["ok"],
        "reason": None if debtor["ok"] else debtor["reason"],
        "account_context": payment_account_context(row["psu_type"]),
        "is_primary": row["is_primary"] is True,
      }
    )
  return accounts
