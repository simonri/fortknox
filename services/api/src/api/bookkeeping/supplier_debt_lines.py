"""Supplier debts from before the books moved here, paid on a batch match (lib/bookkeeping/supplier-debt-lines.ts,
bookkeeping.api.15).

Typed stub: only what lib/api/schemas.ts reads at the f55bc8614 pin, ported early by platform.delta.03
(stubs/platform.csv). resolveAccountRole(PINNED_JURISDICTION, 'accounts_payable') is 2440.
"""

from typing import Any

from api.common.invariants.account_number import ACCOUNT_NUMBER_RE
from api.common.zod import compile_js_regex

SUPPLIER_DEBT_DEFAULT_ACCOUNT = "2440"
SUPPLIER_DEBT_DESCRIPTION_MAX = 100

_SUPPLIER_DEBT_GROUP = SUPPLIER_DEBT_DEFAULT_ACCOUNT[0:3]
_ACCOUNT_NUMBER = compile_js_regex(ACCOUNT_NUMBER_RE)


def is_supplier_debt_account(account: Any) -> bool:
  """A leverantörsskuld account, 2440 to 2449."""
  return isinstance(account, str) and _ACCOUNT_NUMBER.search(account) is not None and account.startswith(_SUPPLIER_DEBT_GROUP)
