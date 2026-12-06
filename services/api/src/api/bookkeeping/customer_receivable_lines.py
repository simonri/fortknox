"""Customer receivables from before the books moved here, settled on a batch match
(lib/bookkeeping/customer-receivable-lines.ts, bookkeeping.api.14).

Typed stub: only what lib/api/schemas.ts reads at the f55bc8614 pin, ported early by platform.delta.03
(stubs/platform.csv). resolveAccountRole(PINNED_JURISDICTION, 'accounts_receivable') is 1510.
"""

from typing import Any

from api.common.invariants.account_number import ACCOUNT_NUMBER_RE
from api.common.zod import compile_js_regex

CUSTOMER_RECEIVABLE_DEFAULT_ACCOUNT = "1510"
CUSTOMER_RECEIVABLE_DESCRIPTION_MAX = 100

_CUSTOMER_RECEIVABLE_GROUP = CUSTOMER_RECEIVABLE_DEFAULT_ACCOUNT[0:3]
_ACCOUNT_NUMBER = compile_js_regex(ACCOUNT_NUMBER_RE)


def is_customer_receivable_account(account: Any) -> bool:
  """A kundfordran account, 1510 to 1519."""
  return isinstance(account, str) and _ACCOUNT_NUMBER.search(account) is not None and account.startswith(_CUSTOMER_RECEIVABLE_GROUP)
