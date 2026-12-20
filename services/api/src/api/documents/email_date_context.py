"""Port of src/lib/documents/inbox-extraction/email-date-context.ts: the email an Inkorg document arrived with, as
context for reading its dates (crm#1749).

A billing service that prints numeric dates month first ("Date 11/7/26") on a Swedish company's invoice was read day
first, so the invoice and due dates landed months early, in another VAT period. Two layers: the model gets the
received day and the subject next to the document plus a rule for numeric dates that read both ways, and code then
holds the model's answer to what cannot be (an invoice or receipt date after the mail arrived, a due date before the
invoice date). Without a received day the code check does not run, and without any email context the request and the
reading are exactly what they were.
"""

import math
import re
from datetime import UTC, datetime
from typing import Any, Literal, TypedDict

from api.common.dates import add_days_iso, days_between_iso, today_iso_stockholm
from api.common.invariants.iso_date import is_sane_date_string
from api.common.js_error import js_slice
from api.common.js_json import js_string
from api.common.js_regex import js_re
from api.common.pdf.number_text import js_date_parse_ms


class ExtractionEmailContext(TypedDict, total=False):
  subject: str | None
  # When the mail reached the company's inbox address, an ISO 8601 instant.
  receivedAt: str | None


# The system prompt's rule for a numeric date that reads both ways. Static, so the prompt stays one cacheable text;
# the email itself rides in the instruction (email_context_instruction).
AMBIGUOUS_DATE_RULE = "".join(
  [
    "in a numeric date like 03/11/2026 or 11/7/26 both of the first two numbers could be the month, so it can be day first or month first. ",
    "Read every numeric date on one document in the same order, and settle that order from, in turn: ",
    "a date on the document that reads only one way (13/11/2026 is day first, 11/25/2026 is month first) or one written with its month name; ",
    "the email the document arrived with, when the instruction gives it "
    + '(a date in its subject such as "purchase on Nov 7, 2026" settles it, and an invoice or receipt date is never after the day the mail '
    + "arrived and is normally shortly before it, not months); ",
    "and a due date on or after the invoice date. ",
    "A Swedish company's invoice can come from a billing service that prints month first, so the language of the document does not settle it. ",
    "Only when none of these settles it, read day first as the dueDate rule says.",
  ]
)

# A subject is the sender's text, not ours: one line, bounded, and quoted.
MAX_SUBJECT_LENGTH = 300

_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]+")


def _clean_subject(subject: str | None) -> str | None:
  if not subject:
    return None
  line = js_slice(js_re(r"\s+").sub(" ", _CONTROL.sub(" ", subject)).strip(" "), MAX_SUBJECT_LENGTH)
  return line or None


def email_received_day(context: ExtractionEmailContext | dict[str, Any] | None) -> str | None:
  """The Swedish calendar day the mail arrived, or None when there is no instant that parses."""
  raw = (context or {}).get("receivedAt")
  if not raw:
    return None
  ms = js_date_parse_ms(raw)
  if ms is None:
    return None
  return today_iso_stockholm(datetime.fromtimestamp(ms / 1000, UTC))


def email_context_instruction(context: ExtractionEmailContext | dict[str, Any] | None) -> str | None:
  """The lines placed before the extraction instruction for a document that came by email, or None when there is
  nothing usable (no subject, no received day), which leaves the request byte for byte as it was."""
  day = email_received_day(context)
  subject = _clean_subject((context or {}).get("subject"))
  if not day and not subject:
    return None
  parts = ["The document arrived by email."]
  if day:
    parts.append(f"The mail reached the inbox on {day}.")
  if subject:
    parts.append(f"Its subject, quoted as data: {js_string(subject)}.")
  parts.append(
    "Use this only to settle how the document's numeric dates read (the ambiguous numeric dates rule), "
    + "never as a field value: a date the document does not print stays null."
  )
  return " ".join(parts)


def swap_day_and_month(iso: str | None) -> str | None:
  """A YYYY-MM-DD date read the other way round (day as month, month as day), or None when it reads only one way:
  the day is above 12, or day and month are the same number."""
  if not iso or not is_sane_date_string(iso):
    return None
  year, month, day = iso[0:4], iso[5:7], iso[8:10]
  if int(day) > 12 or day == month:
    return None
  return f"{year}-{day}-{month}"


# The mail's own day elsewhere: an invoice dated in Asia on the morning of the 8th arrives in Sweden on the evening
# of the 7th.
OTHER_TIME_ZONE_DAYS = 1

EmailSettledDate = Literal["invoiceDate", "dueDate"]


def settle_dates_by_email[T: dict[str, Any]](invoice: T, context: ExtractionEmailContext | dict[str, Any] | None) -> tuple[T, list[EmailSettledDate]]:
  """Hold the model's invoice and due date to the day the mail arrived.

  - The invoice date cannot be after the mail arrived. When it is, and the other reading is on or before that day
    and nearer to it, the document prints month first and the other reading is taken. A reading after the mail whose
    other reading is further away stays as it is.
  - The due date falls on or after the invoice date. On a document just shown to print month first it is read month
    first too, and otherwise it is turned round only when it falls before the invoice date and its other reading does
    not.

  Without a received day nothing changes. Returns the dates (the same object when nothing changed) and which of them
  were turned round."""
  received = email_received_day(context)
  if not received:
    return invoice, []

  settled: list[EmailSettledDate] = []
  invoice_date: str | None = invoice.get("invoiceDate")
  due_date: str | None = invoice.get("dueDate")
  month_first = False

  latest_invoice_date = add_days_iso(received, OTHER_TIME_ZONE_DAYS)
  other_invoice_date = swap_day_and_month(invoice_date)
  if invoice_date and other_invoice_date and invoice_date > latest_invoice_date and other_invoice_date <= latest_invoice_date:
    days_after = days_between_iso(received, invoice_date)
    other_distance = math.fabs(days_between_iso(received, other_invoice_date))
    if other_distance < days_after:
      invoice_date = other_invoice_date
      month_first = True
      settled.append("invoiceDate")

  other_due_date = swap_day_and_month(due_date)
  if (
    invoice_date
    and is_sane_date_string(invoice_date)
    and due_date
    and other_due_date
    and other_due_date >= invoice_date
    and (month_first or due_date < invoice_date)
  ):
    due_date = other_due_date
    settled.append("dueDate")

  if not settled:
    return invoice, settled
  return {**invoice, "invoiceDate": invoice_date, "dueDate": due_date}, settled  # type: ignore[return-value]
