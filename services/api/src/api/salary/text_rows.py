"""Textrader on a payslip: words only, no money (src/lib/salary/text-rows.ts, salary.api.12).

Ported early for its first callers: the amount message by platform.delta.03 (lib/api/schemas.ts), the text rules by
salary.delta.01 (the recurring-line commands). validatePayslipLineContent, the vacation row rule and the payslip order
come with salary.api.12.
"""

from collections.abc import Mapping
from typing import Any

from api.common.js_regex import js_re
from api.common.zod import js_trim

TEXT_ROW_ITEM_TYPE = "text"

# Longest text a row may carry after normalisation, in UTF-16 units as in the TS.
TEXT_ROW_MAX_LENGTH = 200

TEXT_ROW_AMOUNT_MESSAGE = "En textrad har inget belopp. Lägg beloppet på en egen rad."
TEXT_ROW_QUANTITY_MESSAGE = "En textrad har inget antal eller á-pris."
TEXT_ROW_BLANK_MESSAGE = "En textrad måste ha en text."
TEXT_ROW_TOO_LONG_MESSAGE = f"En textrad får vara högst {TEXT_ROW_MAX_LENGTH} tecken."


_LINE_BREAKS = js_re(r"\s*[\r\n]+\s*")


def is_text_row(line: Mapping[str, Any]) -> bool:
  return line.get("item_type") == TEXT_ROW_ITEM_TYPE


def normalize_text_row(text: str) -> str:
  """The text as stored and printed: trimmed, every line break (with the spaces around it) collapsed to one space."""
  return js_trim(_LINE_BREAKS.sub(" ", text))


def validate_text_row(line: Mapping[str, Any]) -> dict[str, str] | None:
  """None when acceptable, else `{field, message}`: words present, no amount, no quantity, no à-pris. Flags and account
  are not checked because the commands force them."""
  text = normalize_text_row(line.get("description") or "")
  if text == "":
    return {"field": "description", "message": TEXT_ROW_BLANK_MESSAGE}
  if len(text.encode("utf-16-le", "surrogatepass")) // 2 > TEXT_ROW_MAX_LENGTH:
    return {"field": "description", "message": TEXT_ROW_TOO_LONG_MESSAGE}
  if line.get("amount") is not None and line["amount"] != 0:
    return {"field": "amount", "message": TEXT_ROW_AMOUNT_MESSAGE}
  if line.get("quantity") is not None:
    return {"field": "quantity", "message": TEXT_ROW_QUANTITY_MESSAGE}
  if line.get("unit_price") is not None:
    return {"field": "unit_price", "message": TEXT_ROW_QUANTITY_MESSAGE}
  return None
