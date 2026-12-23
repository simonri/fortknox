"""Voucher series helpers (port of lib/bookkeeping/voucher-series-resolver.ts): mapping journal_entries.source_type to
a default series per company_settings, naming and listing the series, formatting voucher labels and parsing them back.
resolveDefaultSeriesForSource was ported early by bookkeeping.api.01 for the engine, parseVoucher and
STANDARD_VOUCHER_SERIES_MAP by bookkeeping.api.02, the rest by bookkeeping.api.09. All pure."""

import math
import re
from collections.abc import Iterable, Mapping
from typing import Any, Literal

from api.common.js_json import js_number, utf16_sort_key
from api.common.zod import js_trim

_SERIES_LETTER = re.compile(r"[A-Z]")

# The conventional Swedish verifikationsserier and what each one is for: Fortnox's list, verbatim (the letters are not
# prescribed by law; BFL 5 kap. 7 § only requires an unbroken numbering within each series). The labels stay Swedish
# in both locales.
VOUCHER_SERIES_PRESETS: tuple[dict[str, str], ...] = (
  {"letter": "A", "label": "Redovisning"},
  {"letter": "B", "label": "Kundfakturor"},
  {"letter": "C", "label": "Inbetalningar från kunder"},
  {"letter": "D", "label": "Leverantörsfakturor"},
  {"letter": "E", "label": "Utbetalningar till leverantörer"},
  {"letter": "F", "label": "Kassa"},
  {"letter": "G", "label": "Avskrivning"},
  {"letter": "H", "label": "Periodisering"},
  {"letter": "I", "label": "Bokslut"},
  {"letter": "J", "label": "Revisor"},
  {"letter": "K", "label": "Lön"},
  {"letter": "L", "label": "Kontantfaktura"},
  {"letter": "M", "label": "Momsrapport"},
)


def voucher_series_label(letter: str, labels: Mapping[str, Any] | None = None) -> str:
  """voucherSeriesLabel: the company's own name for the letter (company_settings.voucher_series_labels, trimmed) first,
  the Swedish preset second, '' when neither exists."""
  custom = labels.get(letter) if labels else None
  if isinstance(custom, str) and len(js_trim(custom)) > 0:
    return js_trim(custom)
  for preset in VOUCHER_SERIES_PRESETS:
    if preset["letter"] == letter:
      return preset["label"]
  return ""


def build_voucher_series_options(labels: Mapping[str, Any] | None, extra_letters: Iterable[Any]) -> list[dict[str, str]]:
  """buildVoucherSeriesOptions: the closed list every series picker offers, the presets in their fixed order and then
  every other single capital letter the company uses (`extra_letters`) or has named (`labels`' keys), deduplicated
  and sorted, each with its voucher_series_label."""
  seen = {preset["letter"] for preset in VOUCHER_SERIES_PRESETS}
  extras: dict[str, None] = {}

  def consider(value: Any) -> None:
    if isinstance(value, str) and _SERIES_LETTER.fullmatch(value) and value not in seen:
      extras[value] = None

  for value in extra_letters:
    consider(value)
  for key in labels or {}:
    consider(key)
  return [
    *({"letter": preset["letter"], "label": voucher_series_label(preset["letter"], labels)} for preset in VOUCHER_SERIES_PRESETS),
    *({"letter": letter, "label": voucher_series_label(letter, labels)} for letter in sorted(extras, key=utf16_sort_key)),
  ]


# The standard voucher series per journal_entries.source_type: A stays the general series, the reskontra, lön, moms,
# periodisering and bokslut flows get their own letters. A company's settings start on it (company_settings default).
STANDARD_VOUCHER_SERIES_MAP: dict[str, str] = {
  "manual": "A",
  "bank_transaction": "A",
  "invoice_created": "B",
  "credit_note": "B",
  "reminder_fee": "B",
  "invoice_paid": "C",
  "invoice_cash_payment": "C",
  "rot_rut_payout": "C",
  "rot_rut_reclaim": "C",
  "supplier_invoice_registered": "D",
  "supplier_credit_note": "D",
  "supplier_invoice_privately_paid": "D",
  "supplier_invoice_paid": "E",
  "supplier_invoice_cash_payment": "E",
  "accrual": "H",
  "year_end": "I",
  "result_appropriation": "I",
  "salary_payment": "K",
  "webshop_order": "L",
  "vat_settlement": "M",
  "opening_balance": "A",
  "currency_revaluation": "A",
  "inbox_item": "A",
  "import": "A",
  "system": "A",
  "storno": "A",
  "correction": "A",
  "stripe_payout": "A",
  "expense_claim": "A",
  "expense_payout": "A",
}


def is_standard_voucher_series_map(map_: Any) -> bool:
  """isStandardVoucherSeriesMap: True when `map_` assigns every source type exactly the standard letter. Extra keys
  are ignored. The settings form disables "Använd standarduppsättningen" with it."""
  if not isinstance(map_, Mapping):
    return False
  return all(source_type in map_ and map_[source_type] == letter for source_type, letter in STANDARD_VOUCHER_SERIES_MAP.items())


def resolve_default_series_for_source(settings: Mapping[str, Any] | None, source_type: str) -> str:
  """company_settings.default_voucher_series_per_source_type[source_type] when it is a single capital letter, else
  'A'. Accepts the settings row (the column key present, even as null) or the bare map."""
  if not settings:
    return "A"
  map_candidate = settings["default_voucher_series_per_source_type"] if "default_voucher_series_per_source_type" in settings else settings
  if not map_candidate or not isinstance(map_candidate, Mapping):
    return "A"
  value = map_candidate.get(source_type)
  if isinstance(value, str) and _SERIES_LETTER.fullmatch(value):
    return value
  return "A"


def apply_default_series_to_map(current_map: Mapping[str, Any] | None, prev_default: str, next_default: str) -> dict[str, Any]:
  """applyDefaultSeriesToMap: source types still following the previous global default move to the new one; explicit
  overrides are kept. Returns a new map."""
  return {key: next_default if value == prev_default else value for key, value in (current_map or {}).items()}


def format_voucher(entry: Mapping[str, Any], *, separator: Literal["", "-"] = "") -> str:
  """formatVoucher: "A12" for display, '-' while the voucher number is null or 0 (a draft). The series is lifted to
  uppercase and falls back to 'A' when null or empty. `separator="-"` gives "A-12", only for the v1 API fields that are
  documented in that form (voucher_label on the transaction voucher link, ...)."""
  number = entry.get("voucher_number")
  if number is None or number == 0:
    return "-"
  series_raw = entry.get("voucher_series")
  series = series_raw.upper() if isinstance(series_raw, str) and series_raw else "A"
  return f"{series}{separator}{number if isinstance(number, str) else js_number(number)}"


_VOUCHER_LABEL = re.compile(r"^([A-Z])[ -]?(\d+)$", re.ASCII)


def parse_voucher(formatted: Any) -> tuple[str, int] | None:
  """parseVoucher: a voucher label as users type it ("A209", "a 209", "A-209") as (series, number), or None. The
  series is one letter A-Z, the number a positive integer.

  The digits are read as a double, as `parseInt(digits, 10)` does: a run past the double range is Infinity and parses
  to None (never an int of hundreds of digits, nor Python's int-string limit error), and 17+ digit numbers round as
  JS rounds them. The int returned is that double's exact value."""
  if not isinstance(formatted, str):
    return None
  match = _VOUCHER_LABEL.match(js_trim(formatted).upper())
  if not match:
    return None
  number = float(match.group(2))
  if not math.isfinite(number) or number <= 0:
    return None
  return match.group(1), int(number)
