"""The bank side of a booking (lib/bookkeeping/bank-leg.ts, bookkeeping.api.14).

Typed stub: only isCashLedger, which lib/api/schemas.ts reads at the f55bc8614 pin, ported early by
platform.delta.03 (stubs/platform.csv).
"""

from typing import Any

from api.common.zod import compile_js_regex

_CASH_LEDGER = compile_js_regex(r"^19\d{2}$")


def is_cash_ledger(account: Any) -> bool:
  """A BAS 19xx cash ledger (kassa, bank, Swish)."""
  return bool(account) and isinstance(account, str) and _CASH_LEDGER.search(account) is not None
