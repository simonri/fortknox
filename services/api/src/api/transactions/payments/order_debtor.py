"""The paying side of a bank payment: the company's own account and its bank (src/lib/payments/orders/debtor.ts).

Only the BIC pieces paying_account reuses, ported early by banking.delta.10; banking.api.14 ports the rest (resolveDebtor,
loadDebtor, paymentAccountContext).

A payment API addresses the bank by BIC (Open Payments' X-BicFi). The account's bank connection names it first: an Open Payments
connection stores the BIC of the bank the provider read the account from, so a bank outside the lookup tables (Lunar, for one)
pays as its reads do (crm#1314). An Enable Banking connection stores none; then the tables decide: a Swedish IBAN carries a
three-digit bank code right after the check digits, the start of the bank's clearing series, so the clearing table resolves it.
"""

from collections.abc import Mapping
from typing import Any

from api.cash_accounts.ledger_slots import normalize_iban
from api.common.js_regex import js_re
from api.salary.payment.bank_account import lookup_bic_by_clearing

_WS = js_re(r"\s")
_BIC = js_re(r"^[A-Z0-9]{8}([A-Z0-9]{3})?$")


def bic_from_swedish_iban(iban: str) -> str | None:
  """BIC for a Swedish IBAN from its bank code, or None when the code is not confidently known."""
  normalized = normalize_iban(iban)
  if normalized is None or not normalized.startswith("SE") or len(normalized) != 24:
    return None
  return lookup_bic_by_clearing(f"{normalized[4:7]}0")


def connection_bic(connection: Mapping[str, Any] | None) -> str | None:
  """The connection's own BIC in the form a payment call carries (8 or 11 characters), or None when it stores none."""
  bic = _WS.sub("", (connection or {}).get("bic") or "").upper()
  return bic if _BIC.search(bic) else None
