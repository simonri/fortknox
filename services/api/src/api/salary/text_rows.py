"""Textrader on a payslip: words only, no money (src/lib/salary/text-rows.ts, salary.api.12).

Ported early for its first callers: the amount message by platform.delta.03 (lib/api/schemas.ts), the text rules by
salary.delta.01 (the recurring-line commands), the content rule of every payslip row and the vacation row rule by
salary.delta.02 (the payslip-line commands), the payslip order by salary.delta.06 (the payslip data).
"""

from collections.abc import Mapping
from decimal import Decimal
from math import isfinite
from typing import Any

from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.salary.line_item_roles import payslip_line_sign

TEXT_ROW_ITEM_TYPE = "text"

# Stored sort_order of a recurring text row (plus its index); the display order comes from payslip_line_order.
RECURRING_TEXT_SORT_ORDER = 10

# Display bands, in payslip order.
PAYSLIP_LINE_BAND = {"baseSalary": 0, "recurringText": 1, "manualText": 2, "other": 3}

# Longest text a row may carry after normalisation, in UTF-16 units as in the TS.
TEXT_ROW_MAX_LENGTH = 200

TEXT_ROW_AMOUNT_MESSAGE = "En textrad har inget belopp. Lägg beloppet på en egen rad."
TEXT_ROW_QUANTITY_MESSAGE = "En textrad har inget antal eller á-pris."
TEXT_ROW_BLANK_MESSAGE = "En textrad måste ha en text."
TEXT_ROW_TOO_LONG_MESSAGE = f"En textrad får vara högst {TEXT_ROW_MAX_LENGTH} tecken."
TEXT_ROW_RETYPE_MESSAGE = "En rad kan inte göras om till eller från en textrad. Ta bort raden och lägg till en ny."
ZERO_AMOUNT_MESSAGE = "Raden behöver ett belopp som inte är 0 kr. Välj Textrad för en rad med bara text."
NEGATIVE_AMOUNT_MESSAGE = "En förmån eller skattefri ersättning kan inte ha ett negativt belopp. Ett belopp som ska dras från lönen läggs som nettolöneavdrag."
POSITIVE_DEDUCTION_MESSAGE = "Ett bruttolöneavdrag har ett negativt belopp. Lön som ska betalas tillbaka läggs som Korrigering."

VACATION_ITEM_TYPE = "vacation"
VACATION_ROW_MESSAGE = "En semesterrad behöver antal semesterdagar, ett belopp som inte är 0 kr, eller båda."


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


def _is_non_zero_amount(amount: Any) -> bool:
  return isinstance(amount, int | float | Decimal) and not isinstance(amount, bool) and isfinite(amount) and amount != 0


def validate_vacation_row(line: Mapping[str, Any]) -> dict[str, str] | None:
  """A vacation row records the days taken in quantity (the vacation ledger counts them). Its amount is what this
  payslip pays or deducts for them: optional as long as the row carries days, which the calculation then prices."""
  amount = line.get("amount")
  if amount is not None and not isfinite(amount):
    return {"field": "amount", "message": VACATION_ROW_MESSAGE}
  if (line.get("quantity") or 0) > 0 or _is_non_zero_amount(amount):
    return None
  return {"field": "quantity", "message": VACATION_ROW_MESSAGE}


def validate_payslip_line_content(line: Mapping[str, Any]) -> dict[str, str] | None:
  """The one content rule for a payslip row, run by the line commands for every door, each kind judged on its own
  fields: a text row carries words and no amount, a vacation row its days, an amount or both (crm#1331), any other row
  a non-zero amount of a sign its type can mean. None when acceptable, else `{field, message}`."""
  if is_text_row(line):
    return validate_text_row(line)
  if line["item_type"] == VACATION_ITEM_TYPE:
    return validate_vacation_row(line)
  amount: Any = line.get("amount")
  if not _is_non_zero_amount(amount):
    return {"field": "amount", "message": ZERO_AMOUNT_MESSAGE}
  sign = payslip_line_sign(line["item_type"])
  if sign == "positive" and amount < 0:
    return {"field": "amount", "message": NEGATIVE_AMOUNT_MESSAGE}
  if sign == "negative" and amount > 0:
    return {"field": "amount", "message": POSITIVE_DEDUCTION_MESSAGE}
  return None


def payslip_line_band(line: Mapping[str, Any]) -> int:
  """Which display band a row belongs to."""
  if line.get("item_type") in ("monthly_salary", "hourly_salary"):
    return PAYSLIP_LINE_BAND["baseSalary"]
  if is_text_row(line):
    return PAYSLIP_LINE_BAND["recurringText" if line.get("source_recurring_line_id") else "manualText"]
  return PAYSLIP_LINE_BAND["other"]


def payslip_line_order(line: Mapping[str, Any]) -> tuple[int, float]:
  """The sort key of the payslip order (comparePayslipLines), shared by the PDF and the run-employee page: the base
  salary row, the recurring text rows, manual text rows, then every other row by sort_order. Stable on ties."""
  return payslip_line_band(line), float(line.get("sort_order") or 0)
