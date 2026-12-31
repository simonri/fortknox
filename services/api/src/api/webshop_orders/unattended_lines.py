"""The lines an order books with when no person reviews them (src/lib/webshop-orders/unattended-lines.ts, ported early by
webshops.api.01): the bulk sweep (one verifikat per order) and the day booking (one verifikat per day and payment method)
both derive each order's lines here, so the two can never disagree on which orders a machine may book.

Only DERIVED lines pass, never guessed ones: an order the store cancelled without a refund, an empty vat_breakdown (the
ratio-inferred fallback), a destination outside Sweden the store's country rules do not cover, a missing destination in a
store with rules, a non-Swedish rate on the Swedish accounts, an invoice-mode payment method, an unresolved exchange rate,
or a gap between the gross total and the VAT breakdown above MAX_RESIDUAL_SEK is refused per order and pointed at the
single-order dialog, where a person sees the lines.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.logging import Logger
from api.vat.moms_box_mapping import MomsBox
from api.webshop_orders.book_order import assert_order_bookable, resolve_order_fx
from api.webshop_orders.booking_lines import build_order_booking, resolve_payment_account, route_order, unsupported_swedish_rates
from api.webshop_orders.booking_status import is_cancelled_without_refund
from api.webshop_orders.country_routing import uses_revenue_template


@dataclass(frozen=True, slots=True)
class ZeroRateTemplate:
  """The bulk template's 0 % account and whether an order's country contradicts its momsdeklaration box (#1912)."""

  account: str
  box: MomsBox | None
  contradicted: Callable[[str], bool]


@dataclass(frozen=True, slots=True)
class UnattendedLines:
  """The derived lines, with the order's exchange rate resolved on `order`."""

  order: dict[str, Any]
  lines: list[dict[str, Any]]


@dataclass(frozen=True, slots=True)
class UnattendedRefusal:
  """A refusal with a structured-error `code`, or, without one, the `error` a guard's read or the builder raised."""

  code: str | None
  details: dict[str, Any] | None = None
  error: Exception | None = None


async def derive_unattended_order_lines(
  session: AsyncSession,
  company_id: UUID | str,
  order: Mapping[str, Any],
  settings: Mapping[str, Any] | None,
  log: Logger,
  *,
  payment_account: str | None = None,
  revenue_accounts: Mapping[int, str] | None = None,
  zero_rate: ZeroRateTemplate | None = None,
  persist_fx: bool = True,
) -> UnattendedLines | UnattendedRefusal:
  """deriveUnattendedOrderLines. `payment_account` overrides the payment counter-account, `revenue_accounts` is the bulk
  dialog's revenue template per Swedish rate; `persist_fx=False` (a dry run) resolves a rate without storing it."""
  # A guard whose read failed refuses this order alone: a bulk run or a day goes on with the rest.
  try:
    guard_failure = await assert_order_bookable(session, company_id, order)
  except Exception as err:
    return UnattendedRefusal(None, error=err)
  if guard_failure is not None:
    return UnattendedRefusal(guard_failure["code"], guard_failure.get("details"))

  # A machine cannot tell a payment that was never taken from money the shop kept: a person voids or books the order.
  if is_cancelled_without_refund(order):
    return UnattendedRefusal("WEBSHOP_ORDER_CANCELLED_IN_STORE")

  # No split from the store: a ratio-INFERRED bucket must never become an immutable verifikat without a reviewing user.
  if not order["vat_breakdown"]:
    return UnattendedRefusal("WEBSHOP_ORDER_VAT_BREAKDOWN_MISSING")

  # Destination outside Sweden (crm#1032): the store's country rules must cover every VAT bucket.
  routing = route_order(order, settings)
  if routing.unrouted_rates:
    return UnattendedRefusal("WEBSHOP_ORDER_COUNTRY_NOT_ROUTED", {"customer_country": routing.country, "rates": routing.unrouted_rates})
  if routing.destination_unknown:
    return UnattendedRefusal("WEBSHOP_ORDER_COUNTRY_UNKNOWN")

  # A non-Swedish rate on the Swedish accounts would fall back to the 25 % ones and book foreign VAT as utgående moms.
  bad_rates = unsupported_swedish_rates(routing)
  if bad_rates:
    return UnattendedRefusal("WEBSHOP_ORDER_UNSUPPORTED_VAT_RATE", {"rates": bad_rates})

  if zero_rate and order["customer_country"]:
    country = order["customer_country"].upper()
    # Only the buckets the template books: one a country rule routes never reaches the 0 % template account.
    has_zero_rate_amount = any(r.bucket["rate"] == 0 and r.bucket["net"] != 0 for r in routing.buckets if uses_revenue_template(r))
    if has_zero_rate_amount and zero_rate.contradicted(country):
      return UnattendedRefusal("WEBSHOP_ORDER_ZERO_RATE_CONTEXT_MISMATCH", {"account": zero_rate.account, "box": zero_rate.box, "customer_country": country})

  # Booking an invoice-flow method directly would post a wrong clearing leg and foreclose Skapa faktura for the order. An
  # account override does not bypass this: it changes the account, not the flow the merchant configured.
  if resolve_payment_account(order, settings)["invoiceMode"]:
    return UnattendedRefusal("WEBSHOP_ORDER_INVOICE_MODE_METHOD")

  resolved = await resolve_order_fx(session, company_id, order, log, persist=persist_fx)
  if resolved is None:
    return UnattendedRefusal("WEBSHOP_ORDER_FX_UNRESOLVED")

  try:
    booking = build_order_booking(order=resolved, settings=settings, payment_account=payment_account, revenue_accounts=revenue_accounts)
  except ValueError as err:
    # Only an unresolved SEK amount raises, which resolve_order_fx already excluded; belt and braces per order.
    return UnattendedRefusal(None, error=err)

  # The gross total and the VAT breakdown disagree (missing shipping tax, gift cards, mangled orders): a person decides.
  if booking.gap:
    return UnattendedRefusal("WEBSHOP_ORDER_RESIDUAL_TOO_LARGE", {"residual": float(abs(booking.gap.amount))})
  return UnattendedLines(resolved, booking.lines)
