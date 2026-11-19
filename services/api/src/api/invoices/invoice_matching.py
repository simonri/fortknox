"""The pure scoring helpers of src/lib/invoices/invoice-matching.ts that voucher matching shares (ported early by
invoicing.api.01 for voucher-matching.ts): CONFIDENCE, amountsMatchExact, amountsMatchFuzzy, customerNameMatches and
descriptionMentionsReference. The transaction -> invoice matcher itself (findInvoiceMatchCandidates,
getBestInvoiceMatch) stays with invoicing.api.06.

Amounts are the doubles PostgREST handed the TS; the comparisons run on floats as the TS did.
"""

from typing import Any

from api.common.js_regex import js_re
from api.money import js_math_round, to_double


class CONFIDENCE:
  """Confidence thresholds, shared by transaction -> invoice and existing-verifikat -> invoice matching."""

  OCR_REFERENCE_MATCH = 0.99
  # A reference key inside the free bank text rather than the reference field.
  OCR_REFERENCE_IN_TEXT = 0.85
  # Voucher matching: the invoice number sits in the verifikat text but the amount does not settle the invoice.
  REFERENCE_AMOUNT_MISMATCH = 0.9
  EXACT_AMOUNT_CUSTOMER = 0.95
  EXACT_AMOUNT_ONLY = 0.80
  FUZZY_AMOUNT_CUSTOMER = 0.70
  FUZZY_AMOUNT_ONLY = 0.50
  MIN_THRESHOLD = 0.50


# ±1% for FX fees.
_FUZZY_TOLERANCE = 0.01


def amounts_match_exact(transaction_amount: Any, invoice_total: Any) -> bool:
  """Both rounded to two decimals (`Math.round(x * 100) / 100`) and compared."""
  tx = js_math_round(to_double(transaction_amount) * 100) / 100
  inv = js_math_round(to_double(invoice_total) * 100) / 100
  return tx == inv


def amounts_match_fuzzy(transaction_amount: Any, invoice_total: Any) -> bool:
  """Within ±1%, the tolerance capped at 500 SEK to prevent false positives on large invoices."""
  total = to_double(invoice_total)
  if total == 0:
    return False
  diff = abs(to_double(transaction_amount) - total)
  tolerance = min(total * _FUZZY_TOLERANCE, 500)
  return diff <= tolerance


_WHITESPACE = js_re(r"\s+")


def customer_name_matches(customer_name: str | None, transaction_description: str, merchant_name: str | None) -> bool:
  """Whether any significant word (more than two characters) of the customer name appears in the transaction."""
  if not customer_name:
    return False
  search_terms = [term for term in _WHITESPACE.split(customer_name.lower()) if len(term) > 2]
  search_text = f"{transaction_description} {merchant_name or ''}".lower()
  return any(term in search_text for term in search_terms)


def _is_digit(ch: str) -> bool:
  return "0" <= ch <= "9"


def description_mentions_reference(description: str | None, reference: str | int | None) -> bool:
  """Whether `reference` appears in `description` as a whole number: whitespace is stripped from both sides first,
  then a hit may not touch a digit on either side (keeps ankomstnummer 14 out of "Levbet Tele2 (1814)")."""
  if not description or reference is None:
    return False
  haystack = _WHITESPACE.sub("", description).lower()
  needle = _WHITESPACE.sub("", str(reference)).lower()
  if len(needle) < 2:
    return False
  start = 0
  while start + len(needle) <= len(haystack):
    at = haystack.find(needle, start)
    if at == -1:
      return False
    before = haystack[at - 1] if at > 0 else ""
    after = haystack[at + len(needle)] if at + len(needle) < len(haystack) else ""
    if not _is_digit(before) and not _is_digit(after):
      return True
    start = at + 1
  return False
