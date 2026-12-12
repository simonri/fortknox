"""Exchange-rate resolution for supplier-invoice WRITE paths (port of src/lib/currency/supplier-invoice-rate.ts).

Every surface that creates a `supplier_invoices` row goes through here (POST /supplier-invoices, the v1 create, the
invoice-inbox convert), so the currency policy, the SEK column arithmetic and the "no rate" refusal are defined once
and no surface can drift into storing a NULL rate again. The booking path refuses a foreign invoice without a rate
(SI_FX_RATE_MISSING) rather than posting it at a fabricated 1:1 rate, so the rate is resolved at CREATE time, where
the user still has the invoice in front of them.

Legal basis: ML 8 kap 21-23 § allows the Riksbanken-published mid-rate or the latest ECB rate, one source used
consistently; fetch_exchange_rate reads Riksbanken's SWEA series. Rate date: the invoice date, which is also the date
the registration verifikat is posted on and the period-lock check runs against (delivery_date would be the stricter
anchor under ML 8 kap 21 §; deliberately not used, as in Accounted).

Failure semantics: fetch_exchange_rate already degrades (exchange_rates cache, 7-day look-back, the most recent
cached observation) and returns None only when there is no observation to be had. Then the result is `ok: False` and
the caller rejects the create.
"""

import math
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.format import _civil_from_days
from api.common.pdf.number_text import js_date_parse_ms
from api.common.shared_types import CURRENCIES
from api.currency import riksbanken
from api.currency.currency_utils import sek_of_foreign
from api.money import Number, to_double

SUPPORTED_CURRENCIES: frozenset[str] = frozenset(CURRENCIES)
"""Currencies a supplier invoice can be registered in; each has a Riksbanken series (test_riksbanken.py TestCurrencies)."""

MAX_PLAUSIBLE_FX_RATE = 100000
"""Upper plausibility bound for a caller-supplied rate (the match_batch_allocate RPC's 0 < rate < 100000 guard): a
rate that far out is as unusable as NULL, and accepting it would store total_sek at an absurd multiple."""

_MS_PER_DAY = 86_400_000


class ResolvedSupplierInvoiceRate(TypedDict):
  currency: str
  """Normalised ISO code actually used ('SEK' when the caller omitted one)."""
  rate: Number
  """Multiplier from invoice currency to SEK. Always 1 for a SEK invoice, so the *_sek columns equal their
  invoice-currency counterparts instead of staying NULL."""
  exchangeRate: Number | None
  """Value for supplier_invoices.exchange_rate: None for a SEK invoice (1 SEK = 1 SEK is not a rate), never None for
  a foreign one."""
  exchangeRateDate: str | None
  """Value for supplier_invoices.exchange_rate_date: the observation date of the rate used (verifiable under BFL
  5 kap). None for SEK, and for a caller-supplied rate whose source cannot be vouched for."""
  source: Literal["sek", "supplied", "fetched"]
  """Where the rate came from. Diagnostics only; never affects the arithmetic."""


@dataclass(frozen=True, slots=True)
class SupplierInvoiceRateResult:
  """`{ ok: true, rate }` or `{ ok: false, currency, invoiceDate, temporary? }`."""

  ok: bool
  rate: ResolvedSupplierInvoiceRate | None = None
  currency: str | None = None
  invoiceDate: str | None = None
  temporary: bool | None = None
  """True when the lookup failed because Riksbanken rate-limited or failed the request: the rate exists and the same
  call works a minute later. A staged operation is then handed back instead of consumed."""


def _finite(value: Number) -> bool:
  return math.isfinite(to_double(value))


def _utc_day(ms: int) -> str:
  """`date.toISOString().split('T')[0]` of an epoch-ms time value."""
  return riksbanken.iso_day(*_civil_from_days(ms // _MS_PER_DAY))


async def resolve_supplier_invoice_exchange_rate(
  session: AsyncSession | None, *, invoice_date: str, currency: str | None = None, supplied_rate: Number | None = None
) -> SupplierInvoiceRateResult:
  """The exchange rate for a supplier invoice about to be written.

  1. SEK invoice (or none given) -> rate 1, no stored exchange_rate.
  2. A positive caller-supplied rate below MAX_PLAUSIBLE_FX_RATE -> trusted (the web form pre-fills it, and a user who
     read the rate off the invoice must be able to override us). A rate at or above the bound is refused, not
     silently replaced by a fetch.
  3. Otherwise -> fetched from Riksbanken for the invoice date, WITH the session so the shared exchange_rates cache
     is consulted and populated.
  4. Nothing fetched -> `ok: False`; the caller refuses the create (SI_FX_RATE_MISSING).

  Never raises: anything unexpected in the fetch folds into the same `ok: False` refusal rather than a 500.
  """
  currency = currency or "SEK"

  if currency == "SEK":
    return SupplierInvoiceRateResult(ok=True, rate={"currency": currency, "rate": Decimal(1), "exchangeRate": None, "exchangeRateDate": None, "source": "sek"})

  refused = SupplierInvoiceRateResult(ok=False, currency=currency, invoiceDate=invoice_date)
  if supplied_rate is not None and _finite(supplied_rate) and to_double(supplied_rate) > 0:
    # A fat-fingered 100000+ bounces back for correction rather than being swapped for a number the user never saw.
    if to_double(supplied_rate) >= MAX_PLAUSIBLE_FX_RATE:
      return refused
    return SupplierInvoiceRateResult(
      ok=True,
      rate={"currency": currency, "rate": supplied_rate, "exchangeRate": supplied_rate, "exchangeRateDate": None, "source": "supplied"},
    )

  # Unknown ISO code: no Riksbanken series exists, so there is nothing to fetch.
  if currency not in SUPPORTED_CURRENCIES:
    return refused

  parsed_ms = js_date_parse_ms(invoice_date)
  if parsed_ms is None:
    return refused

  try:
    fetched = await riksbanken.fetch_exchange_rate(currency, _utc_day(parsed_ms), session)  # type: ignore[arg-type]
  except Exception:
    # fetch_exchange_rate swallows its own network errors, but a future refactor could raise: treat it as "no rate",
    # never as a reason to guess one.
    fetched = None

  if not fetched or not _finite(fetched["rate"]) or to_double(fetched["rate"]) <= 0:
    if riksbanken.is_exchange_rate_temporarily_unavailable(currency):
      return SupplierInvoiceRateResult(ok=False, currency=currency, invoiceDate=invoice_date, temporary=True)
    return refused

  return SupplierInvoiceRateResult(
    ok=True,
    rate={
      "currency": currency,
      "rate": fetched["rate"],
      "exchangeRate": fetched["rate"],
      "exchangeRateDate": fetched.get("date"),
      "source": "fetched",
    },
  )


class SupplierInvoiceSekAmounts(TypedDict):
  subtotal_sek: Decimal
  vat_amount_sek: Decimal
  total_sek: Decimal


def supplier_invoice_sek_amounts(rate: ResolvedSupplierInvoiceRate, *, subtotal: Number, vat_amount: Number, total: Number) -> SupplierInvoiceSekAmounts:
  """The three SEK columns on supplier_invoices, from one resolved rate, so every write path produces identical
  numbers. A SEK invoice resolves to rate 1, so total_sek == total (an ordinary Swedish supplier invoice used to
  keep total_sek NULL, and SEK-reporting readers saw nothing). Each is sek_of_foreign: the one öre rounding of
  amount x rate on their decimals."""
  return {
    "subtotal_sek": sek_of_foreign(subtotal, rate["rate"]),
    "vat_amount_sek": sek_of_foreign(vat_amount, rate["rate"]),
    "total_sek": sek_of_foreign(total, rate["rate"]),
  }


__all__ = [
  "MAX_PLAUSIBLE_FX_RATE",
  "ResolvedSupplierInvoiceRate",
  "SupplierInvoiceRateResult",
  "SupplierInvoiceSekAmounts",
  "resolve_supplier_invoice_exchange_rate",
  "supplier_invoice_sek_amounts",
]
