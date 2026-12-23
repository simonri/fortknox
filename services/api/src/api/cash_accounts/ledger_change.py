"""Change which 19xx ledger account a synced bank account books on, for a connection of either aggregator
(src/lib/cash-accounts/ledger-change.ts, banking.api.13).

Stub (PLAN 4.10) for PATCH /bank/connections/{id}/ledgers (banking.api.10)."""

from typing import Any

from api.cash_accounts.manage import CashAccountOperationContext
from api.common.port_stub import PortStub
from api.invoices.service import OperationOutcome


async def change_bank_account_ledgers(
  ctx: CashAccountOperationContext, connection_id: str, accounts: list[dict[str, Any]], *, dry_run: bool = False
) -> OperationOutcome:
  """changeBankAccountLedgers: `accounts` is `[{uid, ledger_account}]`; the answer (or the preview) `{connection_id,
  moves}`."""
  raise PortStub("src/lib/cash-accounts/ledger-change.ts:changeBankAccountLedgers")
