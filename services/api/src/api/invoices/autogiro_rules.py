"""src/lib/invoices/autogiro/rules.ts (ported early by invoicing.api.15): the rules an Autogiro debit has to keep, pure so
the routes and the file writer agree.

Source: Bankgirot, "Bg Autogiro Användarmanual" (december 2025):
  - 3.2.2: the payer is told the amount and the day at least eight banking days before the payment day; an ordinary invoice
    that says the amount is debited by Autogiro is that notice.
  - 3.3 (tidsgränser): a payment file reaches Bankgirot by 19.00 the banking day before the first payment day, so the
    earliest payment day is the first banking day after today.
  - 3.3.3: a payment day that is not a banking day runs the next one.
Bg Autogiro Teknisk manual (november 2021) 7.3: the payer number is up to 16 digits and the reference (here the invoice's
OCR) up to 16 characters.
"""

import re

from api.common.dates import add_days_iso
from api.transactions.payments.bank_days import earliest_execution_date_iso, next_bank_day_iso

# Banking days of notice the payer gets before the payment day.
NOTICE_BANKING_DAYS = 8

# The longest reference Bankgirot carries back in its reports.
MAX_REFERENCE_LENGTH = 16


def normalize_payer_number(value: str | None) -> str | None:
  """A payer number as Bankgirot treats it: digits only, without leading zeros. None when it is not 1-16 digits."""
  digits = re.sub(r"[\s-]", "", value or "")
  return re.sub(r"^0+(?=[0-9])", "", digits) if re.fullmatch(r"[0-9]{1,16}", digits) else None


def add_banking_days(iso: str, count: int) -> str:
  """The `count`-th banking day after the given day (the day itself never counts)."""
  day = iso
  for _ in range(count):
    day = next_bank_day_iso(add_days_iso(day, 1))
  return day


def debit_date_for(*, due_date: str, notice_date: str, today: str) -> str:
  """The payment day of an invoice's debit: its due date (moved to a banking day), but never before the payer has had eight
  banking days' notice from the day the invoice went out, and never before the first banking day after today."""
  return max(next_bank_day_iso(due_date), add_banking_days(notice_date, NOTICE_BANKING_DAYS), earliest_execution_date_iso(today))


def debit_reference(ocr: str) -> str | None:
  """The debit's reference: the invoice's OCR when it fits Bankgirot's field, else None."""
  return ocr if re.fullmatch(rf"[0-9]{{2,{MAX_REFERENCE_LENGTH}}}", ocr) else None
