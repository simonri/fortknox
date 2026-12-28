"""The kundförlust vouchers' words (port of the server's part of src/lib/customer-loss/text.ts; what the invoice page's dialogs print
is the web's)."""

from collections.abc import Mapping
from typing import Any

from api.common.js_error import js_slice
from api.common.js_regex import js_re
from api.common.zod import js_trim

_MAX_DESCRIPTION = 250
_WHITESPACE = js_re(r"\s+")


def invoice_label(invoice: Mapping[str, Any]) -> str:
  """How a voucher names the invoice: its number, or a draft marker."""
  number = invoice["invoice_number"]
  return number if number is not None else f"utkast {str(invoice['id'])[:8]}"


def decision_description(event: str, label: str, reason: str) -> str:
  """ "Konstaterad kundförlust faktura 1042 (Konkurs)", capped for the voucher text."""
  base = f"{event} faktura {label}"
  why = _WHITESPACE.sub(" ", js_trim(reason))
  if not why:
    return base
  full = f"{base} ({why})"
  return full if js_slice(full, _MAX_DESCRIPTION) == full else f"{js_slice(full, _MAX_DESCRIPTION - 2)}…)"
