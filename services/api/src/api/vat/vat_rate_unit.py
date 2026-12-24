"""The unit of a supplier invoice's VAT rate (src/lib/vat/vat-rate-unit.ts)."""

import math
from decimal import Decimal
from typing import Any

from api.common.js_json import js_to_number


def _number(value: Any) -> float:
  """Number(value) of what a rate arrives as: null is 0, a string is read as JS reads it, anything else is NaN."""
  if value is None:
    return 0.0
  if isinstance(value, str):
    return js_to_number(value)
  return float(value) if isinstance(value, int | float | Decimal) else math.nan


def normalize_vat_rate_to_fraction(rate: Any) -> float:
  """normalizeVatRateToFraction: a supplier-invoice VAT rate in the database's decimal-fraction unit, the underlying rate
  unchanged. Values above 1 are percentages; values already between 0 and 1 pass through. A unit normalizer, not a
  Swedish-rate validator: imported foreign VAT such as 19 % must remain 0.19 instead of being rewritten."""
  n = _number(rate)
  if not math.isfinite(n) or n < 0:
    return 0.0
  fraction = n / 100 if n > 1 else n
  return fraction if fraction <= 1 else 0.0
