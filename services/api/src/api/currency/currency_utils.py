"""Currency conversion helpers for journal entry generators (port of src/lib/bookkeeping/currency-utils.ts).

All journal entry line amounts (debit_amount / credit_amount) must be in SEK. These helpers resolve the SEK amount
from the currency fields on invoices, transactions and supplier invoices. Rounding is the TS's inline
`Math.round(x * 100) / 100` on the double the TS held (api.money.js_round2); results are Decimal.
"""

from typing import NotRequired, TypedDict

from api.common.port_stub import PortStub
from api.money import Number, js_round2, multiply_ore, to_double


def _is_sek(currency: str | None) -> bool:
  """`!currency || currency === 'SEK'`: unset (legacy data) means SEK."""
  return not currency or currency == "SEK"


def sek_of_foreign(amount: Number, rate: Number) -> Number:
  """A foreign amount in kronor, in whole öre: the one rounding of amount x rate.

  On the decimals the two numbers are written with, half away from zero, as PostgreSQL's round(amount * rate, 2)
  answers on numeric: the double product lands on the wrong side of a half öre (30 x 10.9455 is 328.36499... as a
  double, 328.365 in decimals: 328.37). The sign stays outside the magnitude, so minus an amount converts to minus its
  SEK and a credit note cancels its invoice to the öre. The rate is the caller's and must be positive:
  resolve_sek_amount_or_null is the ladder for a row that may have none."""
  return multiply_ore(amount, rate)


def is_kronor_currency(currency: str | None) -> bool:
  """Whether an amount in `currency` is already kronor: SEK in any case, or no code at all (transactions.currency
  defaults to SEK, and a legacy row may carry none). The first step of resolve_sek_amount_or_null."""
  return not currency or currency.upper() == "SEK"


def resolve_sek_amount_or_null(amount: Number, amount_sek: Number | None, currency: str | None, exchange_rate: Number | None) -> Number | None:
  """The SEK amount for a journal entry line, or None when the row carries no honest way to express it in kronor.
  The single conversion ladder; any code that WRITES to the ledger uses this one, not resolve_sek_amount.

  1. Currency is SEK (or unset) -> the amount already IS kronor (returned as given).
  2. amount_sek is populated -> the pre-computed SEK value, rounded to öre.
  3. A positive exchange_rate -> amount * exchange_rate, rounded to öre.
  4. Otherwise None: returning the foreign number would relabel 100 EUR as 100 SEK and scale every leg of the
     verifikat by the same wrong factor, so it would still balance and nothing downstream could detect it (an
     understated ruta 05/10, an oriktig uppgift under SFL 49 kap 4 §).
  """
  if _is_sek(currency):
    return amount
  if amount_sek is not None:
    return js_round2(amount_sek)
  if exchange_rate is not None and to_double(exchange_rate) > 0:
    return js_round2(to_double(amount) * to_double(exchange_rate))
  return None


def resolve_sek_amount(amount: Number, amount_sek: Number | None, currency: str | None, exchange_rate: Number | None) -> Number:
  """Lenient variant of resolve_sek_amount_or_null that falls back to the raw amount when no SEK value can be
  established. READ-ONLY CODE ONLY: the fallback exists for legacy rows predating the FX columns, which are
  overwhelmingly SEK; never call it on a path that writes journal entry lines."""
  resolved = resolve_sek_amount_or_null(amount, amount_sek, currency, exchange_rate)
  return amount if resolved is None else resolved


class CurrencyMetadata(TypedDict):
  currency: NotRequired[str]
  amount_in_currency: NotRequired[Number]
  exchange_rate: NotRequired[Number]


def build_currency_metadata(currency: str | None, amount_in_currency: Number | None, exchange_rate: Number | None) -> CurrencyMetadata:
  """Currency metadata fields for a journal entry line: empty for SEK (no metadata needed), else the currency, the
  amount in it when known and the rate when positive."""
  if _is_sek(currency):
    return {}
  out: CurrencyMetadata = {"currency": currency}  # type: ignore[typeddict-item]
  if amount_in_currency is not None:
    out["amount_in_currency"] = amount_in_currency
  if exchange_rate is not None and to_double(exchange_rate) > 0:
    out["exchange_rate"] = exchange_rate
  return out


def is_ledger_currency(currency: str | None) -> bool:
  """`isLedgerCurrency` (src/lib/bookkeeping/currency-utils.ts at f55bc8614): whether an amount in `currency` is
  already the ledger's SEK. Owned by ledger; a stub for platform.delta.07's format_row_amount until ledger brings this
  module to the pin."""
  raise PortStub("src/lib/bookkeeping/currency-utils.ts:isLedgerCurrency")
