"""The default voucher series per source type (lib/bookkeeping/voucher-series-resolver.ts resolveDefaultSeriesForSource,
ported early by bookkeeping.api.01 for the engine; parseVoucher and STANDARD_VOUCHER_SERIES_MAP ported early by
bookkeeping.api.02 for the verifikat list's search and the company-settings default; the rest of the file stays with bookkeeping.api.09)."""

import re
from collections.abc import Mapping
from typing import Any

from api.common.zod import js_trim

_SERIES_LETTER = re.compile(r"[A-Z]")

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


_VOUCHER_LABEL = re.compile(r"^([A-Z])[ -]?(\d+)$", re.ASCII)


def parse_voucher(formatted: Any) -> tuple[str, int] | None:
  """parseVoucher: a voucher label as users type it ("A209", "a 209", "A-209") as (series, number), or None. The
  series is one letter A-Z, the number a positive integer."""
  if not isinstance(formatted, str):
    return None
  match = _VOUCHER_LABEL.match(js_trim(formatted).upper())
  if not match:
    return None
  number = int(match.group(2))
  if number <= 0:
    return None
  return match.group(1), number
