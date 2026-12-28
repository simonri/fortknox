"""src/lib/invoices/duplicate-guard-currency.ts (ported early by invoicing.api.01): currency handling for the
plus-minus tolerance bands of the duplicate-payment / invoice-suggestion guards.

A band is only ever applied to a column in the same currency: same currency on both sides compares raw magnitudes,
different currencies compare in SEK from STORED conversions only, and no stored conversion means not comparable (the
candidate is excluded, never compared as a raw number). The TS planned one PostgREST sweep per currency; the sweep
dicts keep its shape (`currencyFilter` is the PostgREST argument, kept for parity; SQL callers filter with
`currency_sql`).

Amounts are the TS's doubles, rounded with `round_ore` (Decimal results).
"""

import math
import re
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from api.currency.currency_utils import sek_of_foreign
from api.money import round_ore, to_double


def normalize_currency_code(code: str | None) -> str:
  """Case-insensitive, and a missing code means SEK (`transactions.currency` / `invoices.currency` are nullable with
  DEFAULT 'SEK')."""
  return (code or "SEK").upper()


def _is_safe_currency_code(code: str) -> bool:
  return re.fullmatch(r"[A-Z]{3}", code) is not None


def currency_row_filter(code: str) -> str:
  """The TS's PostgREST `.or()` argument restricting a query to rows in `code` (SEK also accepts NULL)."""
  return "currency.is.null,currency.eq.SEK" if code == "SEK" else f"currency.eq.{code}"


def currency_sql(code: str, column: str = "currency") -> str:
  """The SQL predicate `currency_row_filter` stands for. `code` must be a clean ISO code (planAmountSweeps checks)."""
  if not _is_safe_currency_code(code):
    raise ValueError("currency_sql: code must be an ISO 4217 code")
  return f"({column} IS NULL OR {column} = 'SEK')" if code == "SEK" else f"{column} = '{code}'"


def tolerance_band(value: Any, pct: float) -> dict[str, Decimal]:
  """Plus-minus `pct` band around `value`, as positive magnitudes."""
  magnitude = abs(to_double(value))
  return {"low": round_ore(magnitude * (1 - pct)), "high": round_ore(magnitude * (1 + pct))}


def plan_amount_sweeps(reference: Mapping[str, Any], pct: float) -> dict[str, Any]:
  """The sweeps needed so the band and the column always share a unit: always the same-currency sweep, plus a SEK
  sweep for a foreign reference with a stored SEK value. A foreign reference without one gets only its own sweep and
  `crossCurrencyUnverifiable: True`; a currency that is not a clean ISO code gets none."""
  sweeps: list[dict[str, Any]] = []
  currency = reference["currency"]
  if not _is_safe_currency_code(currency):
    return {"sweeps": sweeps, "crossCurrencyUnverifiable": True}

  own = tolerance_band(reference["amount"], pct)
  sweeps.append({"currencyFilter": currency_row_filter(currency), "currency": currency, "low": own["low"], "high": own["high"]})

  if currency == "SEK":
    return {"sweeps": sweeps, "crossCurrencyUnverifiable": False}

  if reference.get("sek") is None:
    return {"sweeps": sweeps, "crossCurrencyUnverifiable": True}

  sek = tolerance_band(reference["sek"], pct)
  sweeps.append({"currencyFilter": currency_row_filter("SEK"), "currency": "SEK", "low": sek["low"], "high": sek["high"]})
  return {"sweeps": sweeps, "crossCurrencyUnverifiable": False}


def _within_band(value: Any, reference: Any, pct: float) -> bool:
  band = tolerance_band(reference, pct)
  magnitude = abs(to_double(value))
  return to_double(band["low"]) <= magnitude <= to_double(band["high"])


def magnitudes_within_tolerance(reference: Mapping[str, Any], row: Mapping[str, Any], pct: float) -> bool:
  """Do `reference` and `row` agree within `pct` in a unit they actually share? False when none exists."""
  if reference["currency"] == row["currency"]:
    return _within_band(row["amount"], reference["amount"], pct)
  if reference.get("sek") is None or row.get("sek") is None:
    return False
  return _within_band(row["sek"], reference["sek"], pct)


def _number(value: Any) -> float | None:
  """`value == null ? null : Number(value)`."""
  if value is None:
    return None
  try:
    return to_double(value)
  except (TypeError, ValueError, ArithmeticError):
    return math.nan


def invoice_amount_sek(amount: Any, currency: str, total: Any = None, total_sek: Any = None, exchange_rate: Any = None) -> Decimal | None:
  """invoiceAmountSek: the SEK magnitude of an invoice amount (total, or the unpaid remaining), or None when no stored
  conversion establishes one. A partially paid invoice takes the same proportion of `total_sek`; a zero total_sek
  (the column DEFAULT) counts as not stored."""
  a = _number(amount)
  if a is None or not math.isfinite(a):
    return None
  if currency == "SEK":
    return round_ore(abs(a))

  t = _number(total)
  ts = _number(total_sek)
  if t is not None and math.isfinite(t) and t != 0 and ts is not None and math.isfinite(ts) and ts != 0:
    return round_ore(abs((a / t) * ts))

  rate = _number(exchange_rate)
  if rate is not None and math.isfinite(rate) and rate > 0:
    return round_ore(sek_of_foreign(abs(a), rate))
  return None
