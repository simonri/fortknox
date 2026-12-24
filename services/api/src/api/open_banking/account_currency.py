"""The currency an Enable Banking account is stored and routed under (port of
src/extensions/general/enable-banking/lib/account-currency.ts, ported early by banking.api.01).

Several banks report 'XXX' (ISO 4217 "no currency"). Stored verbatim it made the account unbookable: each
transaction arrives with its own currency (SEK), and the bank-booking guards look the cash account up by the
transaction's currency (feedback seq 753539). A reported currency that is not a usable ISO code ('XXX', empty,
missing) is resolved from what is already known about the same physical account, strongest first; without any,
SEK. Never returns 'XXX'.
"""

import re
from collections.abc import Iterable

NO_CURRENCY = "XXX"
FALLBACK_CURRENCY = "SEK"
_JS_TRIM = "\t\n\v\f\r                  　﻿"


def usable_currency(value: object) -> str | None:
  """usableCurrency: an ISO 4217 code other than 'XXX', upper-cased; None for 'XXX', empty, missing or malformed."""
  code = value.strip(_JS_TRIM).upper() if isinstance(value, str) else ""
  return code if re.fullmatch(r"[A-Z]{3}", code) and code != NO_CURRENCY else None


def resolve_account_currency(reported: object, evidence: Iterable[object] = ()) -> str:
  for candidate in (reported, *evidence):
    code = usable_currency(candidate)
    if code:
      return code
  return FALLBACK_CURRENCY
