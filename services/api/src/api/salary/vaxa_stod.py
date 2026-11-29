"""Växa-stöd under Lag (2025:1334): from 2026 a refund the employer applies for, not a reduced avgiftssats (port of
src/lib/salary/vaxa-stod.ts, ported early by salary.api.01). The engine never reduces the avgifter for an eligible
employee and never flags one in the AGI; it only notes the refund the company can apply for."""

import calendar
import re
from typing import Any

VAXA_STOD_REFUND_FROM = "2026-01-01"
VAXA_STOD_AGI_FIELDS_RETIRED_FROM = 202601
VAXA_STOD_CONFIGURED_CAP_FROM = "2024-05-01"
VAXA_STOD_MAX_MONTHS = 24
# The engine's refund note: an instruction to the employer, so the employee's lönespecifikation leaves it out.
VAXA_STOD_REFUND_STEP_LABEL = "Växa-stöd: ansök om återbetalning hos Skatteverket"

_START = re.compile(r"^(\d{4})-(\d{2})-\d{2}")


def vaxa_stod_last_day(start: str) -> str | None:
  """Last day of the VAXA_STOD_MAX_MONTHS-th calendar month from the start month; None for a non-ISO start."""
  match = _START.match(start)
  if not match:
    return None
  last_month_index = int(match.group(1)) * 12 + (int(match.group(2)) - 1) + VAXA_STOD_MAX_MONTHS - 1
  year = last_month_index // 12
  month = (last_month_index % 12) + 1
  day = calendar.monthrange(year, month)[1]
  return f"{year}-{month:02d}-{day:02d}"


def is_vaxa_stod_refund_month(window: dict[str, Any], payment_date: str) -> bool:
  """Whether a payment on this date is one the company can apply for a refund on (never past the 24 months)."""
  if not window.get("eligible") or not window.get("start"):
    return False
  if payment_date < VAXA_STOD_REFUND_FROM:
    return False
  last_day = vaxa_stod_last_day(window["start"])
  if last_day is None:
    return False
  end = window["end"] if window.get("end") is not None and window["end"] < last_day else last_day
  return payment_date >= window["start"] and payment_date <= end


def vaxa_stod_refund_warning(employee_names: list[str]) -> str | None:
  if not employee_names:
    return None
  return (
    f"Växa-stöd dras inte av i arbetsgivardeklarationen: avgifterna för {', '.join(employee_names)} redovisas utan växa-stöd. "
    + "Ansök om återbetalning hos Skatteverket när månadens arbetsgivardeklaration är lämnad, senast ett år efter kalendermånaden. "
    + "Förväntat belopp står i beräkningsdetaljerna där det kan beräknas. "
    + "Taket gäller per kalendermånad: har någon fått flera utbetalningar samma månad, räkna taket på summan av dem."
  )
