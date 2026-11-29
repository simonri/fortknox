"""src/lib/invoices/display.ts (ported early by invoicing.api.01): how invoice numbers and lines display."""

import re
from collections.abc import Mapping
from typing import Any

INVOICE_NUMBER_DRAFT_LABEL = "(Utkast)"

# JS `\s`, which String.prototype.trim also strips: the Unicode white space and line terminators. Python's `\s` on
# str differs (it matches U+001C..U+001F and lacks U+FEFF), so the set is spelled out.
JS_WHITESPACE = "\t\n\v\f\r   " + "".join(map(chr, range(0x2000, 0x200B))) + "    　﻿"
_JS_WHITESPACE_RUN = re.compile(f"[{re.escape(JS_WHITESPACE)}]+")


def invoice_number_display(value: str | None) -> str:
  return value if value is not None else INVOICE_NUMBER_DRAFT_LABEL


def invoice_display_number(invoice: Mapping[str, Any]) -> str:
  """Self-billing invoices we received carry the counterparty's number in `external_invoice_number` (our own
  `invoice_number` is null by design), so fall back to it before the draft label."""
  number = credit_confirm_number(invoice)
  return number if number is not None else INVOICE_NUMBER_DRAFT_LABEL


def credit_confirm_number(invoice: Mapping[str, Any]) -> str | None:
  """The number a user types to confirm crediting an invoice; None when it carries no number at all."""
  for key in ("invoice_number", "external_invoice_number"):
    if invoice.get(key) is not None:
      return invoice[key]
  return None


def to_single_line(text: str | None) -> str:
  """Collapse a possibly multi-line description to one line (Peppol cbc:Name, journal entry and SIE texts)."""
  return _JS_WHITESPACE_RUN.sub(" ", text or "").strip(JS_WHITESPACE)


def is_text_like_line(item: Mapping[str, Any]) -> bool:
  """A pure text row: line_type 'text', or a product row with no quantity and no unit price (both zero/absent)."""
  return item.get("line_type") == "text" or (not item.get("quantity") and not item.get("unit_price"))
