"""The procentregeln vacation pay rate (port of src/lib/salary/vacation-pay-rate.ts, ported early by salary.api.01):
the statutory floor per entitlement (Semesterlagen 16 b §: 12 %, 14.4 % at 30 days) that a kollektivavtal may only
improve on (2 a §). Pinned by tests/parity/salary (vacation_pay_rate_*)."""

import math
from decimal import Decimal
from typing import Any

from api.common.js_error import js_trim
from api.common.js_json import js_to_number
from api.money import round_ore_double, to_double

STATUTORY_VACATION_PAY_RATE = 0.12
STATUTORY_VACATION_PAY_RATE_30_DAYS = 0.144

# The DB CHECK and schema bounds; the entitlement-dependent floor is resolve_vacation_pay_rate's.
VACATION_PAY_RATE_MIN = STATUTORY_VACATION_PAY_RATE
VACATION_PAY_RATE_MAX = 0.3


def statutory_vacation_pay_rate(vacation_days_per_year: Any) -> float:
  return STATUTORY_VACATION_PAY_RATE_30_DAYS if to_double(vacation_days_per_year) >= 30 else STATUTORY_VACATION_PAY_RATE


def resolve_vacation_pay_rate(vacation_days_per_year: Any, vacation_pay_rate: Any) -> float:
  """The kollektivavtal rate when it is ABOVE the statutory rate for the entitlement, else the statutory rate."""
  statutory = statutory_vacation_pay_rate(vacation_days_per_year)
  if isinstance(vacation_pay_rate, int | float | Decimal) and not isinstance(vacation_pay_rate, bool):
    rate = to_double(vacation_pay_rate)
    if math.isfinite(rate) and rate > statutory:
      return rate
  return statutory


def vacation_pay_rate_from_percent_input(raw: Any) -> float | None:
  """ "13,5" -> 0.135; empty input means statutory (None)."""
  text = js_trim(raw).replace(",", ".", 1) if isinstance(raw, str) else ""
  if text == "":
    return None
  percent = js_to_number(text)
  if not math.isfinite(percent):
    return None
  return round_ore_double(percent) / 100


def vacation_pay_rate_to_percent(rate: Any) -> float | str:
  if not isinstance(rate, int | float | Decimal) or isinstance(rate, bool) or not math.isfinite(to_double(rate)):
    return ""
  return round_ore_double(to_double(rate) * 100)
