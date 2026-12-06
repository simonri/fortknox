"""BAS result-account ranges (lib/bookkeeping/result-account-ranges.ts, bookkeeping.api.15).

Typed stub: only what lib/api/schemas.ts reads at the f55bc8614 pin, ported early by platform.delta.03
(stubs/platform.csv); the owner ports the rest of the file.
"""

from api.common.zod import compile_js_regex

_INTEREST_INCOME_ACCOUNT = compile_js_regex(r"^8(25|26|31|36)\d$")


def is_bas_interest_income_account(account: str) -> bool:
  """BAS ränteintäkter: 825x, 826x, 831x and 836x."""
  return _INTEREST_INCOME_ACCOUNT.search(account) is not None
