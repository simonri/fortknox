"""The journal lines that PREFILL the booking of a webshop order (src/lib/webshop-orders/booking-lines.ts). Pure; never
books anything on its own.

Shape for an order row (Swish 500 kr incl. 25 %): debit the payment account (mapped by payment_method) with the gross,
credit 3001 with the net and 2611 with the VAT, per rate. Refund rows mirror. A rounding residual up to MAX_RESIDUAL_SEK
goes to 3740; a larger gap never does (OrderBookingGap).

A Shopify order shipped outside Sweden books each VAT bucket on the store's country rules (country_routing.py) instead,
e.g. 3106/2670 for an OSS sale; a bucket no rule covers keeps the Swedish accounts here, which only the single dialog may
show. Non-SEK orders book in SEK via the row's stored exchange_rate, every line with its currency metadata; callers gate
on total_sek first. `order` is a webshop_orders row.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Literal

from api.bookkeeping.gross_split import split_gross_vat
from api.currency.currency_utils import sek_of_foreign
from api.invoices.paid_at_issue import DEFAULT_PAYMENT_ACCOUNT
from api.money import Number, from_double, round_ore, to_double
from api.webshop_orders.country_routing import CountryRule, OrderRouting, route_order_buckets, uses_swedish_accounts

# Default revenue account per Swedish VAT rate: the BAS 2026 "Försäljning inom Sverige" accounts.
DEFAULT_REVENUE_ACCOUNT_BY_RATE: Mapping[int, str] = MappingProxyType({25: "3001", 12: "3002", 6: "3003", 0: "3004"})

# Output VAT account per rate.
VAT_ACCOUNT_BY_RATE: Mapping[int, str] = MappingProxyType({25: "2611", 12: "2621", 6: "2631"})

# Öresavrundning. A residual above öre scale on it means the order's totals do not match its VAT breakdown.
ROUNDING_ACCOUNT = "3740"

# A gap between an order's gross total and its VAT buckets above this (SEK) is not öresavrundning: the prefill never books
# it on 3740, and an unattended booking refuses the order (unattended_lines.py).
MAX_RESIDUAL_SEK = 1

# Every account the prefill can emit, as a closed set. seed_chart_of_accounts() seeds a minimal chart: 3004, 3740 and the
# clearing account are not in it, and the engine refuses an account that is missing or inactive. Callers pass this set to
# ensure_webshop_prefill_accounts, so the accounts our own prefill needs are added on first use, and only ever these.
WEBSHOP_PREFILL_ACCOUNTS: tuple[str, ...] = (
  DEFAULT_PAYMENT_ACCOUNT,
  *DEFAULT_REVENUE_ACCOUNT_BY_RATE.values(),
  *VAT_ACCOUNT_BY_RATE.values(),
  ROUNDING_ACCOUNT,
)


def default_entry_date(order: Mapping[str, Any]) -> str:
  """defaultEntryDate: the day an order's sale is booked on, the day it was paid, else the day it was placed. Bokför's
  default verifikat date and the date of a kontantfaktura made from the order (crm#2322), so both book the sale on the
  same day."""
  return str(order["order_date"] if order["paid_date"] is None else order["paid_date"])[:10]


def fallback_vat_breakdown(total: Number, total_tax: Number) -> list[dict[str, Any]]:
  """fallbackVatBreakdown: when the sync could not build a per-rate breakdown, one bucket whose rate is inferred from the
  tax/net ratio; an unknown mix is presented as a 25% bucket for the user to correct."""
  gross, tax = round_ore(abs(total)), round_ore(abs(total_tax))
  net = round_ore(abs(total) - abs(total_tax))
  if net <= 0:
    return [{"rate": 0, "net": gross, "tax": round_ore(0)}]
  if tax == 0:
    return [{"rate": 0, "net": net, "tax": round_ore(0)}]
  ratio = to_double(tax) / to_double(net)
  rate = next((rate for rate in (25, 12, 6) if abs(ratio - rate / 100) < 0.005), 25)
  return [{"rate": rate, "net": net, "tax": tax}]


def resolve_payment_account(order: Mapping[str, Any], settings: Mapping[str, Any] | None) -> dict[str, Any]:
  """resolvePaymentAccount: {account, invoiceMode, mapped} for the order's payment method under its store's mapping. A
  method the store sends through the invoice flow has invoiceMode, which nudges the dialog toward Skapa faktura."""
  method = order.get("payment_method")
  policy = ((settings or {}).get("payment_method_account_map") or {}).get(method) if method else None
  if not policy:
    return {"account": DEFAULT_PAYMENT_ACCOUNT, "invoiceMode": False, "mapped": False}
  if policy.get("mode") == "invoice":
    return {"account": DEFAULT_PAYMENT_ACCOUNT, "invoiceMode": True, "mapped": True}
  return {"account": policy["account"], "invoiceMode": False, "mapped": True}


def payment_methods_seen(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, str | None]]:
  """paymentMethodsSeen: the payment methods a store's orders carry, each with a display title, in first-seen order (the
  mapping form's rows). A needs_review row's title says why the order is held, so it never names the method."""
  seen: dict[str, str | None] = {}
  for row in rows:
    method = row["payment_method"]
    if method and not seen.get(method):
      seen[method] = None if row["status"] == "needs_review" else row["payment_method_title"]
  return [{"method": method, "title": title} for method, title in seen.items()]


def unsupported_vat_rates(breakdown: Iterable[Mapping[str, Any]]) -> list[Any]:
  """unsupportedVatRates: the distinct rates the Swedish account maps cannot express (a German 19 % OSS bucket). They fall
  back to the 25 % accounts: acceptable only as the single dialog's editable prefill, never in an unreviewed sweep."""
  return sorted({bucket["rate"] for bucket in breakdown if bucket["rate"] not in DEFAULT_REVENUE_ACCOUNT_BY_RATE})


def booking_breakdown(order: Mapping[str, Any]) -> Sequence[Mapping[str, Any]]:
  """bookingBreakdown: the store's own per-rate split, or the ratio-inferred single bucket when it sent none."""
  return order["vat_breakdown"] or fallback_vat_breakdown(order["total"], order["total_tax"])


def route_order(order: Mapping[str, Any], settings: Mapping[str, Any] | None) -> OrderRouting:
  """routeOrder: route an order's VAT buckets through its store's country rules."""
  rules: Sequence[CountryRule] | None = (settings or {}).get("country_account_rules")
  return route_order_buckets(order, booking_breakdown(order), rules)


def unsupported_swedish_rates(routing: OrderRouting) -> list[Any]:
  """unsupportedSwedishRates: unsupported_vat_rates for the buckets that book on the Swedish accounts. A bucket a country rule
  books on its own accounts may carry any rate (19 % to Germany through OSS)."""
  return unsupported_vat_rates(route.bucket for route in routing.buckets if uses_swedish_accounts(route))


type BookingWarning = Literal["country_not_routed", "country_unknown", "zero_rate_foreign", "foreign_vat"]


def resolve_booking_warnings(order: Mapping[str, Any], settings: Mapping[str, Any] | None = None) -> list[BookingWarning]:
  """resolveBookingWarnings: advisory (never blocking) compliance hints for the booking dialog.

  - country_not_routed: a Shopify order shipped outside Sweden with a VAT bucket the store's rules do not cover, so the
    prefill books it on the Swedish accounts (crm#1032). First, since it outranks the rest.
  - country_unknown: is_destination_unknown.
  - zero_rate_foreign: a 0 % amount on an order with a known non-SE country. 3004 (ruta 42) is only right for domestic
    momsfri sales.
  - foreign_vat: VAT charged on a non-SEK order: Swedish output VAT may be wrong over the EU distance-selling threshold. Not
    for a bucket a 'swedish' rule books: the store has answered that question for it (crm#1449)."""
  # The same routing the prefill books from, so a hint never misses a bucket the prefill shows.
  routing = route_order(order, settings)
  warnings: list[BookingWarning] = []
  if routing.unrouted_rates:
    warnings.append("country_not_routed")
  if routing.destination_unknown:
    warnings.append("country_unknown")
  has_zero_rate_amount = any(route.bucket["rate"] == 0 and route.bucket["net"] != 0 for route in routing.buckets if uses_swedish_accounts(route))
  country = order.get("customer_country")
  if has_zero_rate_amount and country and country.upper() != "SE":
    warnings.append("zero_rate_foreign")
  # An order without the store's own split warns whatever its inferred bucket routes to: the rate itself is a guess.
  if (
    order["currency"].upper() != "SEK"
    and order["total_tax"] != 0
    and (not order["vat_breakdown"] or any(route.rule is None and route.bucket["tax"] != 0 for route in routing.buckets))
  ):
    warnings.append("foreign_vat")
  return warnings


def order_booking_description(order: Mapping[str, Any]) -> str:
  """orderBookingDescription: the default verifikat and line description for an order or refund row."""
  if order["row_type"] == "refund":
    return f"Återbetalning order {order['order_number']}"
  method = order["payment_method_title"] or order["payment_method"]
  return f"Order {order['order_number']} ({method})" if method else f"Order {order['order_number']}"


@dataclass(frozen=True, slots=True)
class OrderBookingGap:
  """The part of an order's gross total its VAT buckets do not cover, when it is above MAX_RESIDUAL_SEK. `amount` is in SEK,
  positive when the gross is the larger (in the refund's own direction for a refund row).

  - booked "shipping": the gross is the larger and every bucket books on one rate and one pair of accounts, so the gap is
    split at that rate onto those accounts, like shipping that follows the goods (crm#1993). The lines balance.
  - booked None: several rates, no bucket, or buckets above the gross. The lines leave the gap out and do not balance, so a
    person decides."""

  amount: Decimal
  booked: Literal["shipping"] | None


@dataclass(frozen=True, slots=True)
class OrderBooking:
  """`gap` is None when the gross and the buckets agree within MAX_RESIDUAL_SEK."""

  lines: list[dict[str, Any]]
  gap: OrderBookingGap | None


def build_order_booking_lines(
  *,
  order: Mapping[str, Any],
  settings: Mapping[str, Any] | None = None,
  payment_account: str | None = None,
  revenue_accounts: Mapping[int, str] | None = None,
) -> list[dict[str, Any]]:
  """buildOrderBookingLines: the prefill lines for one order/refund row."""
  return build_order_booking(order=order, settings=settings, payment_account=payment_account, revenue_accounts=revenue_accounts).lines


def build_order_booking(
  *,
  order: Mapping[str, Any],
  settings: Mapping[str, Any] | None = None,
  payment_account: str | None = None,
  revenue_accounts: Mapping[int, str] | None = None,
) -> OrderBooking:
  """buildOrderBooking: build_order_booking_lines with the gap it could not book as öresavrundning. Raises when the SEK
  amount is needed but unresolved.

  `revenue_accounts` is the revenue template per Swedish rate; a rate not in it takes DEFAULT_REVENUE_ACCOUNT_BY_RATE.
  Output VAT accounts are always derived from the rate, and a country rule's own accounts outrank the template."""
  currency = order["currency"].upper()
  is_sek = currency == "SEK"
  rate: Number | None = 1 if is_sek else order["exchange_rate"]
  gross_sek = round_ore(order["total"]) if is_sek else order["total_sek"]
  if gross_sek is None or not rate:
    raise ValueError("Order is missing a resolved SEK amount; booking is blocked until the exchange rate resolves")

  # Refund rows carry negative totals: everything is built from magnitudes and the direction applied at the end.
  gross_side, counter_side = ("credit_amount", "debit_amount") if order["row_type"] == "refund" else ("debit_amount", "credit_amount")
  gross_abs = round_ore(abs(gross_sek))
  description = order_booking_description(order)
  lines: list[dict[str, Any]] = []

  def push(account_number: str, sek_abs: Decimal, side: str, original_abs: Decimal | None) -> None:
    amounts = {"debit_amount": Decimal(0), "credit_amount": Decimal(0), side: sek_abs}
    line = {"account_number": account_number, **amounts, "line_description": description}
    if not is_sek and original_abs is not None:
      line |= {"currency": currency, "amount_in_currency": original_abs, "exchange_rate": rate}
    lines.append(line)

  # Buckets are SIGNED: a discount or gift-card bucket carries a negative net and books on the OPPOSITE side, never as
  # extra revenue. counter_sum is the signed counter-direction total, so the residual stays a pure öre artifact;
  # counter_sum_original is the same total in the order currency, for a gap above the residual limit.
  counter_sum = counter_sum_original = Decimal(0)

  def push_signed(account_number: str, signed_original: Decimal) -> None:
    nonlocal counter_sum, counter_sum_original
    if signed_original == 0:
      return
    counter_sum_original = round_ore(counter_sum_original + signed_original)
    amount_abs = round_ore(abs(signed_original))
    sek_abs = Decimal(sek_of_foreign(amount_abs, rate))
    if sek_abs == 0:
      return
    push(account_number, sek_abs, counter_side if signed_original > 0 else gross_side, amount_abs)
    counter_sum = round_ore(counter_sum + (sek_abs if signed_original > 0 else -sek_abs))

  account = payment_account if payment_account is not None else resolve_payment_account(order, settings)["account"]
  push(account, gross_abs, gross_side, round_ore(abs(order["total"])))

  # The rate and accounts of every bucket with an amount.
  targets: list[tuple[Any, str, str | None]] = []
  for route in route_order(order, settings).buckets:
    bucket, rule = route.bucket, route.rule
    vat_account: str | None
    if rule and rule["mode"] == "accounts":
      # route_order_buckets never routes a bucket with tax to a rule without a VAT account.
      revenue_account, vat_account = rule["revenue_account"], rule.get("vat_account")
    else:
      # A 'swedish' rule may name the revenue account (crm#1449); the VAT account follows the rate.
      templated = (revenue_accounts or {}).get(bucket["rate"])
      default = DEFAULT_REVENUE_ACCOUNT_BY_RATE.get(bucket["rate"], DEFAULT_REVENUE_ACCOUNT_BY_RATE[25])
      revenue_account = (rule or {}).get("revenue_account") or (default if templated is None else templated)
      vat_account = VAT_ACCOUNT_BY_RATE.get(bucket["rate"], VAT_ACCOUNT_BY_RATE[25])
    net, tax = round_ore(bucket["net"]), round_ore(bucket["tax"])
    push_signed(revenue_account, net)
    if vat_account:
      push_signed(vat_account, tax)
    if net != 0 or tax != 0:
      targets.append((bucket["rate"], revenue_account, vat_account))

  # A gap above the residual limit is split at the order's one rate when the gross is the larger, else left out.
  gap: OrderBookingGap | None = None
  bucket_gap = round_ore(gross_abs - counter_sum)
  if abs(bucket_gap) > MAX_RESIDUAL_SEK:
    one_target = targets[0] if targets and all(target == targets[0] for target in targets) else None
    gap_original = round_ore(abs(order["total"]) - counter_sum_original)
    if bucket_gap > 0 and gap_original > 0 and one_target and (one_target[2] or one_target[0] <= 0):
      target_rate, revenue_account, vat_account = one_target
      vat, net_gap = split_gross_vat(to_double(gap_original), to_double(target_rate) / 100)
      push_signed(revenue_account, from_double(net_gap))
      if vat_account:
        push_signed(vat_account, from_double(vat))
      gap = OrderBookingGap(bucket_gap, "shipping")
    else:
      gap = OrderBookingGap(bucket_gap, None)

  # The balance residual (per-line rounding, FX drift) to öresavrundning, only within the limit and on either side. No
  # currency metadata: it is an SEK-conversion artifact.
  residual = round_ore(gross_abs - counter_sum)
  # A split the SEK conversion leaves unbalanced beyond the limit is not booked.
  if gap and abs(residual) > MAX_RESIDUAL_SEK:
    gap = OrderBookingGap(gap.amount, None)
  if residual != 0 and abs(residual) <= MAX_RESIDUAL_SEK:
    push(ROUNDING_ACCOUNT, round_ore(abs(residual)), counter_side if residual > 0 else gross_side, None)

  return OrderBooking(lines, gap)
