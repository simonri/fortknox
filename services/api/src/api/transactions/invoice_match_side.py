"""Which open-invoice intercept a categorization falls under (port of src/lib/transactions/invoice-match-side.ts)."""

from typing import Any, Literal

from api.common.js_regex import js_re

_SUPPLIER_DEBIT = js_re(r"^244\d$")
_BANK_OR_CASH_CREDIT = js_re(r"^1\d{3}$")
_CASH_DEBIT = js_re(r"^19\d{2}$")
_CUSTOMER_CREDIT = js_re(r"^151\d$")


def invoice_match_side(amount: Any, debit_account: str | None, credit_account: str | None, is_business: bool) -> Literal["supplier", "customer"] | None:
  """'supplier' for a plain 244x payment of a supplier invoice from a bank or cash account (money out), 'customer' for a
  plain 151x receipt of a customer payment on a 19xx account (money in), else None. find_invoice_match_suggestion searches
  exactly for these, unless the caller confirmed there is no match."""
  if not is_business:
    return None
  debit, credit = debit_account or "", credit_account or ""
  if amount < 0 and _SUPPLIER_DEBIT.search(debit) and _BANK_OR_CASH_CREDIT.search(credit):
    return "supplier"
  if amount > 0 and _CASH_DEBIT.search(debit) and _CUSTOMER_CREDIT.search(credit):
    return "customer"
  return None
