"""src/lib/invoices/fine-print.ts: the company's fine print on one invoice, in the invoice's language (crm#1735)."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from api.common.zod import js_trim


@dataclass(frozen=True, slots=True)
class InvoiceFinePrint:
  """Each text as stored, or None when unset."""

  # Dröjsmålsränta: what a late payment costs.
  late_fee: str | None
  # Betalningsvillkor: the payment terms footnote.
  credit_terms: str | None


def _stored_text(value: Any) -> str | None:
  """Blank and non-string values count as unset: a row can be written outside the settings schema (scripts, SQL)."""
  return value if isinstance(value, str) and js_trim(value) != "" else None


def invoice_fine_print(settings: Mapping[str, Any] | None, lang: str, *, late_interest_invoice: bool = False) -> InvoiceFinePrint:
  """On an English invoice the company's English text of each, else its Swedish text, each falling back on its own, so an
  English invoice never prints less than a Swedish one would. A Swedish invoice prints the Swedish texts.

  A räntefaktura (`late_interest_invoice`) states no dröjsmålsränta of its own: it charges the interest, and on a claim
  without a due date agreed in advance that statement is what would start new interest (räntelagen 4 §)."""
  stored = settings or {}

  def text(key: str) -> str | None:
    swedish = _stored_text(stored.get(key))
    return (_stored_text(stored.get(f"{key}_en")) or swedish) if lang == "en" else swedish

  return InvoiceFinePrint(
    late_fee=None if late_interest_invoice else text("invoice_late_fee_text"),
    credit_terms=text("invoice_credit_terms_text"),
  )
