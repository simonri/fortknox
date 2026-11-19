"""TS-behavior fakes for purchasing's stubs the salary payment-file code reaches (src/lib/bankgiro/*), used only while
the stub still raises PortStub (fake_if_stubbed), so the cases run the real port once purchasing lands.

Each fake is the TS function it stands in for, translated line for line. luhnCheckDigit, luhnValidate and
validateBankgiroNumber are tenancy's fakes (api.tests.tenancy.owner_fakes).
"""

import re

from api.tests.tenancy.owner_fakes import luhn_validate

# src/lib/bankgiro/account-number.ts
_MOD11_WEIGHTS = [1, 10, 9, 8, 7, 6, 5, 4, 3, 2, 1]


def _mod11_valid(digits: str) -> bool:
  if len(digits) == 0 or len(digits) > len(_MOD11_WEIGHTS):
    return False
  weights = _MOD11_WEIGHTS[len(_MOD11_WEIGHTS) - len(digits) :]
  total = sum(int(d) * w for d, w in zip(digits, weights, strict=True))
  return total != 0 and total % 11 == 0


def _resolve_clearing_rule(clearing4: int) -> tuple[int, int] | None:
  if clearing4 in (3300, 3782):
    return (2, 1)
  ranges = (
    (1100, 1199, 1, 1),
    (1200, 1399, 1, 1),
    (1400, 2099, 1, 1),
    (2400, 2499, 1, 1),
    (3000, 3299, 1, 1),
    (3410, 3999, 1, 1),
    (5000, 5999, 1, 1),
    (7000, 7999, 1, 1),
    (9400, 9449, 1, 1),
    (4000, 4999, 1, 2),
    (6000, 6999, 2, 2),
    (8000, 8999, 2, 3),
  )
  return next(((t, c) for lo, hi, t, c in ranges if lo <= clearing4 <= hi), None)


def validate_swedish_account_checksum(clearing_raw: str | None, account_raw: str | None) -> str:
  clearing = re.sub(r"[^0-9]", "", clearing_raw or "")
  account = re.sub(r"[^0-9]", "", account_raw or "")
  if len(clearing) < 4 or len(account) == 0:
    return "unknown"
  rule = _resolve_clearing_rule(int(clearing[:4]))
  if rule is None:
    return "unknown"
  rule_type, comment = rule
  if rule_type == 1:
    if len(account) > 7:
      return "unknown"
    full = clearing[:4] + account.rjust(7, "0")
    return "valid" if _mod11_valid(full[-10:] if comment == 1 else full) else "invalid"
  if comment == 1:
    if len(account) > 10:
      return "unknown"
    return "valid" if luhn_validate(account.rjust(10, "0")) else "invalid"
  if comment == 2:
    if len(account) > 9:
      return "unknown"
    return "valid" if _mod11_valid(account.rjust(9, "0")) else "invalid"
  if len(account) < 6 or len(account) > 10:
    return "unknown"
  account_ok = luhn_validate(account)
  clearing_ok = luhn_validate(clearing) if len(clearing) == 5 else True
  return "valid" if account_ok and clearing_ok else "invalid"
