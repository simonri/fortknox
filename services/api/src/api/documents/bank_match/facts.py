"""What an underlag says about the payment it expects, read off the one reading (lib/documents/reading) for match on
arrival: whether money left or came back, how much, in which currency, under which OCR and to which giro, and when
(port of src/lib/documents/bank-match/facts.ts).

Only a supplier invoice, a supplier credit note and a receipt are matched: a government letter or another document is
not paid from the bank by the company in a way one bank row settles. A value a person cleared is no value. Pure: no
client, no I/O. The reading is the DocumentReading JSON shape (`fields.<name>.value`).
"""

import math
import re
from collections.abc import Mapping
from decimal import Decimal
from typing import Any, Literal, NotRequired, TypedDict

from api.common.dates import add_days_iso
from api.common.invariants.iso_date import ISO_DATE_RE
from api.common.zod import js_trim
from api.documents.core_receipt_matcher import DATE_TOLERANCE_DAYS
from api.money import Number

type BankMatchKind = Literal["supplier_invoice", "credit_note", "receipt"]

_ISO_DATE = re.compile(ISO_DATE_RE)


class BankMatchFacts(TypedDict):
  kind: BankMatchKind
  # out: the company paid (an invoice, a receipt); in: money came back (a credit note, a refund).
  direction: Literal["out", "in"]
  # The amount due as a magnitude, in `currency`.
  amount: Number
  # Upper-case; SEK when the reading names none.
  currency: str
  # The OCR or payment reference the document prints (remittance information).
  reference: str | None
  # The giro the document asks to be paid to.
  bankgiro: str | None
  plusgiro: str | None
  # The giro on the matched supplier's card, which the bank feed's matcher also compares.
  supplier_bankgiro: str | None
  supplier_plusgiro: str | None
  # The IBAN the document (or, without one, its supplier's card) asks to be paid to. Absent for none.
  iban: NotRequired[str | None]
  issue_date: str | None
  due_date: str | None
  # The seller's name as read, then the matched supplier's own name: the counterparty and its alias.
  names: list[str]
  # The day the item arrived, YYYY-MM-DD: the anchor when the document carries no date.
  arrived_on: str
  # The last four digits of the card the purchase was paid with, as the document or the receipt it came with says
  # (extracted_data.payment); the reading carries no card, so the refresh adds it. None or absent for none.
  card_last4: NotRequired[str | None]


class SupplierCardForMatch(TypedDict):
  """The matched supplier's card, as far as matching reads it."""

  name: str | None
  bankgiro: str | None
  plusgiro: str | None


def _value_of(reading: Mapping[str, Any], field: str) -> Any:
  entry = (reading.get("fields") or {}).get(field)
  if not isinstance(entry, Mapping):
    return None
  return entry.get("value")


def _text(value: object) -> str | None:
  return js_trim(value) if isinstance(value, str) and js_trim(value) != "" else None


def _iso_date(value: object) -> str | None:
  raw = _text(value)
  return raw[:10] if raw and _ISO_DATE.search(raw[:10]) else None


def _is_number(value: object) -> bool:
  """`typeof value === 'number'` on a JSON value: a bool is not a number."""
  return isinstance(value, int | float | Decimal) and not isinstance(value, bool)


def bank_match_facts(reading: Mapping[str, Any], supplier: Mapping[str, Any] | None, arrived_on: str) -> BankMatchFacts | None:
  kind = _value_of(reading, "document_type")
  if kind not in ("supplier_invoice", "credit_note", "receipt"):
    return None
  total = _value_of(reading, "amount_due_for_payment")
  if not _is_number(total) or not math.isfinite(total) or total == 0:
    return None

  names: list[str] = []
  for name in (_text(_value_of(reading, "seller_name")), _text(supplier.get("name") if supplier else None)):
    if name and not any(n.lower() == name.lower() for n in names):
      names.append(name)

  return {
    "kind": kind,
    # A credit note's amounts are below zero in the reading; a receipt below zero is a refund.
    "direction": "in" if kind == "credit_note" or total < 0 else "out",
    "amount": abs(total),
    "currency": (_text(_value_of(reading, "invoice_currency_code")) or "SEK").upper(),
    "reference": _text(_value_of(reading, "remittance_information")),
    "bankgiro": _text(_value_of(reading, "payment_account_bankgiro")),
    "plusgiro": _text(_value_of(reading, "payment_account_plusgiro")),
    "supplier_bankgiro": _text(supplier.get("bankgiro") if supplier else None),
    "supplier_plusgiro": _text(supplier.get("plusgiro") if supplier else None),
    "iban": _text(_value_of(reading, "payment_account_iban")),
    "issue_date": _iso_date(_value_of(reading, "invoice_issue_date")),
    "due_date": None if kind == "receipt" else _iso_date(_value_of(reading, "payment_due_date")),
    "names": names,
    "arrived_on": arrived_on,
  }


class PaymentWindow(TypedDict):
  # YYYY-MM-DD, inclusive.
  start: str
  end: str
  # The days the payment is expected on: the issue date to the due date.
  core_start: str
  core_end: str
  # The last day a late payment is looked for on the amount and the name alone (the payee's giro needs no end): `end`
  # for a receipt, which is paid the day it is dated.
  late_end: str


# How late an invoice may be paid and still be proposed on the amount and the name alone: one more credit period (the
# thirty days the window assumes when the due date is missing) past the due date. A company that pays in weekly or
# monthly runs pays within it; a payment later than that is more likely the next period's than this one's.
LATE_PAYMENT_DAYS = 30


def payment_window(facts: BankMatchFacts) -> PaymentWindow | None:
  """The days a payment of this document may fall on.

  An invoice: the bank feed's supplier-invoice matcher's window for an amount-and-date match
  (lib/invoices/supplier-invoice-matching.ts, pass 3): five days before the invoice date to five days after the due
  date, about thirty days of credit on the side that is missing. A receipt is paid the day it is dated, and a card
  purchase settles days later: five days before it to the receipt matcher's ten after (core-receipt-matcher
  DATE_TOLERANCE_DAYS). None when the document carries no date: then only the OCR can pair it."""
  if facts["kind"] == "receipt":
    day = facts["issue_date"] or facts["arrived_on"]
    end = add_days_iso(day, DATE_TOLERANCE_DAYS)
    return {"start": add_days_iso(day, -5), "end": end, "core_start": day, "core_end": day, "late_end": end}
  issue_date, due_date = facts["issue_date"], facts["due_date"]
  if not issue_date and not due_date:
    return None
  start = add_days_iso(issue_date, -5) if issue_date else add_days_iso(due_date or "", -35)
  end = add_days_iso(due_date, 5) if due_date else add_days_iso(issue_date or "", 35)
  # The due date, or the thirty days of credit the window assumes without one.
  due = due_date or add_days_iso(issue_date or "", 30)
  return {
    "start": start,
    "end": end,
    "core_start": issue_date or due_date or "",
    "core_end": due_date or issue_date or "",
    "late_end": add_days_iso(due, LATE_PAYMENT_DAYS),
  }


def window_due_date(facts: BankMatchFacts) -> str | None:
  """The due date the window above implies, for handing the reading to the supplier-invoice matcher as if it were
  registered: its window then ends where payment_window ends."""
  if facts["kind"] == "receipt":
    day = facts["issue_date"] or facts["arrived_on"]
    return add_days_iso(day, DATE_TOLERANCE_DAYS - 5)
  return facts["due_date"]


# Days the bank-row search spans on either side of every date the item knows.
_SEARCH_MARGIN_DAYS = 60


SearchRange = TypedDict("SearchRange", {"from": str, "to": str})


def search_range(facts: BankMatchFacts, today: str) -> SearchRange:
  """The bank-row dates to read: every date the document and the item know, widened by two months (an OCR pairs a
  payment outside the window), and never ending before today."""
  known = sorted(d for d in (facts["issue_date"], facts["due_date"], facts["arrived_on"]) if d)
  earliest = known[0] if known else facts["arrived_on"]
  latest = known[-1] if known else facts["arrived_on"]
  to = add_days_iso(latest, _SEARCH_MARGIN_DAYS)
  return {"from": add_days_iso(earliest, -_SEARCH_MARGIN_DAYS), "to": to if to > today else today}
