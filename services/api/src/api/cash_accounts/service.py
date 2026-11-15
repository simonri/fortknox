"""Cash account services. Stubs for the parts other modules need before banking is ported (PLAN 4.10)."""

from collections.abc import Sequence
from typing import Any

from api.common.port_stub import PortStub


def resolve_account(cash_accounts: Sequence[Any], cash_account_id: str | None, currency: str) -> dict[str, Any]:
  """The BAS ledger account for a bank transaction: `{"account": "<number>", "fallback": bool}`."""
  raise PortStub("src/lib/cash-accounts/resolve-account.ts:resolveAccount")
