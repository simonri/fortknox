"""A Swedish working label for a bank transaction from the structured codes an ASPSP does send (port of
src/extensions/general/enable-banking/lib/transaction-label.ts, ported early by banking.api.04 for convert_transaction).

Used when free-text remittance and a counterparty name are both absent: the card-purchase / ATM / fee / interest case
that otherwise falls through to a generic placeholder.

Precedence (most specific first):
  1. MCC (merchant_category_code): the merchant kind for a card purchase.
  2. ISO 20022 bank_transaction_code Domain/Family (e.g. "PMNT/CCRD").
  3. Keyword scan over the (often proprietary) code strings.
  4. A bare "PMNT" domain with no recognized family: a direction-based generic.

None when nothing is recognized: the caller falls through to its own final fallback. The regexes keep their JS
semantics (ASCII \\b and \\s, api.common.js_regex).
"""

from collections.abc import Mapping
from typing import Any

from api.common.js_json import js_number
from api.common.js_regex import js_re
from api.common.zod import js_trim

# ISO 20022 External Bank Transaction Codes, keyed by `DOMAIN/FAMILY`.
ISO20022_LABELS: dict[str, str] = {
  "PMNT/RCDT": "Inbetalning",  # ReceivedCreditTransfers
  "PMNT/ICDT": "Betalning",  # IssuedCreditTransfers
  "PMNT/CCRD": "Kortköp",  # CustomerCardTransactions
  "PMNT/MCRD": "Kortköp",  # MerchantCardTransactions
  "PMNT/RDDT": "Autogiro",  # ReceivedDirectDebits
  "PMNT/IDDT": "Autogiro",  # IssuedDirectDebits
  "PMNT/CWDL": "Uttag",  # CashWithdrawal
  "PMNT/CAJT": "Justering",  # CashAdjustments
}

# MCC -> coarse Swedish label. Tiny starter set.
MCC_LABELS: dict[str, str] = {
  "6011": "Uttag",  # ATM / automated cash disbursements
  "5411": "Inköp dagligvaror",  # Grocery stores, supermarkets
}

# Keyword -> label, scanned over the raw (incl. proprietary) code strings as a last resort. Card before withdrawal:
# the flattened Enable Banking description for an ordinary card purchase is often "Kortköp/uttag".
KEYWORD_LABELS = [
  (js_re(r"INTRST|INTEREST|RÄNTA|RANTA", "i"), "Ränta"),
  (js_re(r"\bFEE\b|CHRG|CHARGE|AVGIFT", "i"), "Avgift"),
  (js_re(r"\bCARD\b|KORT|\bPOS\b", "i"), "Kortköp"),
  (js_re(r"ATM|CASH.?WDL|WITHDRAW|UTTAG", "i"), "Uttag"),
  (js_re(r"SALA|SALARY|\bLÖN\b|\bLON\b", "i"), "Lön"),
]

_SEPARATORS = js_re(r"[/\-_.\s]+")


def _mcc_text(mcc: Any) -> str:
  """`String(input.mcc).trim()`."""
  if isinstance(mcc, bool):
    return "true" if mcc else "false"
  if isinstance(mcc, int | float):
    return js_number(mcc)
  return js_trim(str(mcc))


def derive_transaction_label(input_: Mapping[str, Any]) -> str | None:
  """`input_`: {bankTransactionCode, proprietaryBankTransactionCode, mcc, isCredit} (each optional)."""
  # 1. MCC: the most specific signal for card purchases.
  mcc = input_.get("mcc")
  mcc_text = _mcc_text(mcc) if mcc is not None else ""
  if mcc_text and mcc_text in MCC_LABELS:
    return MCC_LABELS[mcc_text]

  codes = [c for c in (input_.get("bankTransactionCode"), input_.get("proprietaryBankTransactionCode")) if isinstance(c, str) and len(js_trim(c)) > 0]

  # 2. ISO 20022 Domain/Family from the structured code.
  for raw in codes:
    parts = [p for p in _SEPARATORS.split(raw.upper()) if p]
    if len(parts) >= 2:
      key = f"{parts[0]}/{parts[1]}"
      if key in ISO20022_LABELS:
        return ISO20022_LABELS[key]

  # 3. Keyword scan over the raw code strings (covers proprietary formats).
  for raw in codes:
    for pattern, label in KEYWORD_LABELS:
      if pattern.search(raw):
        return label

  # 4. Bare "PMNT" domain with no recognized family: direction-based generic.
  is_credit = input_.get("isCredit")
  if is_credit is not None:
    for raw in codes:
      domain = _SEPARATORS.split(raw.upper())[0]
      if domain == "PMNT":
        return "Inbetalning" if is_credit else "Betalning"

  return None
