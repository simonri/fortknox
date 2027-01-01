"""src/lib/bookkeeping/book-direct-prefill.ts, the part a server caller reads (bookkeeping.api.02 ported the file to the
web only, apps/web/src/lib/bookkeeping/book-direct-prefill.ts, while it had no server caller).

bookDirectDocumentCurrency is what documents.api.04's underlagPaymentFacts (bank-match/refresh.ts mayBePaidBy) reads.
"""

import math
from collections.abc import Iterable, Mapping
from typing import Any

from api.common.js_error import is_number
from api.common.zod import js_trim
from api.money import equal_ore, round_ore


def book_direct_document_currency(extracted: Any) -> str:
  """bookDirectDocumentCurrency: the document's currency code, upper-case. A missing or blank currency is SEK, and
  'sek' / 'Sek' match SEK. Any other code is a foreign document."""
  invoice = extracted.get("invoice") if isinstance(extracted, dict) else None
  raw = invoice.get("currency") if isinstance(invoice, dict) else None
  return (js_trim(raw).upper() if isinstance(raw, str) else "") or "SEK"


def book_direct_carries_face_amount(extracted: Any, lines: Iterable[Mapping[str, Any]]) -> bool:
  """bookDirectFxRefusal(extracted, null, lines) === 'face_amount', for a booking with no bank row: a line carries the foreign document's own
  total, to the öre, as its kronor amount (the 100 EUR booked as 100 kr). Kronor typed by hand pass; a document with no total is not checked."""
  if book_direct_document_currency(extracted) == "SEK":
    return False
  totals = extracted.get("totals")
  total = totals.get("total") if isinstance(totals, dict) else None
  if not is_number(total) or not math.isfinite(total):
    return False
  face_amount = round_ore(abs(total))
  if face_amount <= 0:
    return False
  return any(equal_ore(line.get("debit_amount") or 0, face_amount) or equal_ore(line.get("credit_amount") or 0, face_amount) for line in lines)
