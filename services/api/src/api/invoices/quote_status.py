"""src/lib/invoices/quote-status.ts (ported early by invoicing.api.01): the derived quote status and the quote number
preview format."""

from datetime import UTC, datetime
from typing import Any, Literal

type QuoteStatus = Literal["open", "accepted", "declined"]
# What the UI and API report for a quote: the stored decision, or expired.
type EffectiveQuoteStatus = Literal["open", "accepted", "declined", "expired"]


def _today() -> str:
  # new Date().toISOString().split('T')[0]: the UTC date.
  return datetime.now(UTC).date().isoformat()


def is_quote_expired(quote: dict[str, Any], today: str | None = None) -> bool:
  """ "Expired" is derived, never stored: an open quote whose valid_until has passed. Extending valid_until therefore
  un-expires it with no cron and no status write. Accepted and declined quotes never expire."""
  today = today if today is not None else _today()
  valid_until = quote.get("valid_until")
  return quote.get("quote_status") == "open" and bool(valid_until) and valid_until < today


def effective_quote_status(quote: dict[str, Any], today: str | None = None) -> EffectiveQuoteStatus | None:
  if not quote.get("quote_status"):
    return None
  if is_quote_expired(quote, today):
    return "expired"
  return quote["quote_status"]


def format_quote_number(n: int) -> str:
  """Quote numbers are allocated at insert; this mirrors generate_quote_number's format for previews."""
  return f"OF-{str(n).rjust(3, '0')}"
