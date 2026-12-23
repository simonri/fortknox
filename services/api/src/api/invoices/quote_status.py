"""src/lib/invoices/quote-status.ts: the derived quote status, how much of a quote is invoiced and the quote number
preview format."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from api.common.dates import today_iso_stockholm
from api.money import is_zero_ore, round_ore_double, sum_ore, to_double

type QuoteStatus = Literal["open", "accepted", "declined"]
# What the UI and API report for a quote: the stored decision, or expired.
type EffectiveQuoteStatus = Literal["open", "accepted", "declined", "expired"]

# What a quote's status line says: the decision or the derived expiry, and "unsent" for an open quote that never left.
type QuoteDisplayStatus = Literal["open", "accepted", "declined", "expired", "unsent"]


@dataclass(frozen=True, slots=True)
class QuoteInvoicingProgress:
  """How much of a quote has been invoiced. Amounts are excl. VAT, in the quote's currency (the TS's doubles)."""

  quote_subtotal: float
  # Net of the live (non-cancelled) invoices converted from the quote.
  invoiced: float
  # Left to invoice, never below zero.
  remaining: float
  invoice_count: int
  # Something was invoiced and nothing is left (crm#1196).
  fully_invoiced: bool


def quote_invoicing_progress(quote: Mapping[str, Any], conversions: Sequence[Mapping[str, Any]] | None = None) -> QuoteInvoicingProgress:
  """Invoiced so far and remaining on a quote, derived from the invoices made from it: there is no counter to keep in
  step. A quote can be invoiced in parts (crm#1196), so it is done once fully invoiced, not once any invoice exists; a
  cancelled invoice counts for nothing and frees its part again. The database refuses a conversion that would invoice
  more than the quote (invoices_converted_source_guard), so `invoiced` only exceeds the quote when a converted draft was
  edited upwards."""
  live = [row for row in conversions or [] if row.get("status") != "cancelled"]
  quote_subtotal = round_ore_double(to_double(quote.get("subtotal") or 0))
  invoiced = to_double(sum_ore([row.get("subtotal") or 0 for row in live]))
  remaining = max(0.0, round_ore_double(quote_subtotal - invoiced))
  return QuoteInvoicingProgress(
    quote_subtotal=quote_subtotal,
    invoiced=invoiced,
    remaining=remaining,
    invoice_count=len(live),
    fully_invoiced=len(live) > 0 and is_zero_ore(remaining),
  )


def is_quote_expired(quote: dict[str, Any], today: str | None = None) -> bool:
  """ "Expired" is derived, never stored: an open quote whose valid_until has passed. Extending valid_until therefore
  un-expires it with no cron and no status write. Accepted and declined quotes never expire."""
  today = today if today is not None else today_iso_stockholm()
  valid_until = quote.get("valid_until")
  return quote.get("quote_status") == "open" and bool(valid_until) and valid_until < today


def effective_quote_status(quote: dict[str, Any], today: str | None = None) -> EffectiveQuoteStatus | None:
  if not quote.get("quote_status"):
    return None
  if is_quote_expired(quote, today):
    return "expired"
  return quote["quote_status"]


def quote_has_live_follow_up(quote: Mapping[str, Any]) -> bool:
  """An accepted quote is done once a kundorder created from it lives (`orders`; the order is invoiced from then on), or
  once the live invoices converted from it (`conversions`) cover the whole quote. A partly invoiced quote still has a
  next step: invoicing the rest. A cancelled follow-up frees the quote again. The same rules convert_to_invoice and the
  conversion guard enforce."""
  live_order = any(row.get("status") != "cancelled" for row in quote.get("orders") or [])
  return live_order or quote_invoicing_progress(quote, quote.get("conversions")).fully_invoiced


def format_quote_number(n: int) -> str:
  """Quote numbers are allocated at insert; this mirrors generate_quote_number's format for previews."""
  return f"OF-{str(n).rjust(3, '0')}"


def is_unsent_quote(quote: Mapping[str, Any]) -> bool:
  """A quote that has not reached the customer: still status 'draft'. A quote has two separate axes, delivery (status)
  and the customer's decision (quote_status), and only the delivery axis says whether the customer has seen it.
  Accepting or converting such a quote is allowed, but it is never the next step offered first: sending is (crm#1202)."""
  return quote.get("document_type") == "quote" and quote.get("status") == "draft" and bool(quote.get("quote_status"))


def quote_awaits_sending(quote: Mapping[str, Any]) -> bool:
  """The next step offered is sending it: unsent, and the customer has not said yes. Once accepted, converting is the
  natural next step, sent or not."""
  return is_unsent_quote(quote) and quote.get("quote_status") != "accepted"


def quote_display_status(quote: Mapping[str, Any], today: str | None = None) -> QuoteDisplayStatus | None:
  """Expiry outranks unsent: an expired offer needs a new valid_until before it is worth sending."""
  effective = effective_quote_status(dict(quote), today)
  return "unsent" if effective == "open" and is_unsent_quote(quote) else effective
