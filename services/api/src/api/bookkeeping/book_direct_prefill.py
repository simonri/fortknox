"""src/lib/bookkeeping/book-direct-prefill.ts, the part a server caller reads (bookkeeping.api.02 ported the file to the
web only, apps/web/src/lib/bookkeeping/book-direct-prefill.ts, while it had no server caller).

bookDirectDocumentCurrency is what documents.api.04's underlagPaymentFacts (bank-match/refresh.ts mayBePaidBy) reads.
"""

from typing import Any

from api.common.zod import js_trim


def book_direct_document_currency(extracted: Any) -> str:
  """bookDirectDocumentCurrency: the document's currency code, upper-case. A missing or blank currency is SEK, and
  'sek' / 'Sek' match SEK. Any other code is a foreign document."""
  invoice = extracted.get("invoice") if isinstance(extracted, dict) else None
  raw = invoice.get("currency") if isinstance(invoice, dict) else None
  return (js_trim(raw).upper() if isinstance(raw, str) else "") or "SEK"
