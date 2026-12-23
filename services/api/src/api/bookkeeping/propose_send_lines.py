"""The send dialog's proposed verifikat rows (port of lib/bookkeeping/propose-send-lines.ts, ported early by
bookkeeping.api.06).

The lines are the server's own: build_invoice_registration_lines (what the invoice verifikat books) or
build_credit_note_lines (what a credit note books), only converted to form rows (`FormLine` of JournalEntryForm:
amounts as the strings the form holds, '' for zero). No DB: all inputs are plain data. The input keeps the TS's
camelCase keys ({invoice, entityType, deductionBookedSek?}).
"""

from collections.abc import Mapping
from typing import Any

from api.bookkeeping.invoice_lines import InvoiceFxRateMissingError, build_credit_note_lines, build_invoice_registration_lines
from api.common.js_json import js_number
from api.money import Number, js_math_round, round_ore_double, to_double


def to_form_amount(n: Number) -> str:
  """toFormAmount: `Math.round(n * 100) / 100`, '' when that is 0, else its `toString()`."""
  rounded = js_math_round(to_double(n) * 100) / 100
  return "" if rounded == 0 else js_number(rounded)


def to_form_line(line: Mapping[str, Any]) -> dict[str, Any]:
  """A built verifikat line as an editable dialog row, its dimension bag copied (only when non-empty)."""
  row: dict[str, Any] = {
    "account_number": line["account_number"],
    "debit_amount": to_form_amount(line["debit_amount"]),
    "credit_amount": to_form_amount(line["credit_amount"]),
    "line_description": line.get("line_description") or "",
  }
  bag = line.get("dimensions")
  if bag:
    # A copy per line: editing one row's bag must not leak into another.
    row["dimensions"] = dict(bag)
  return row


def propose_send_lines(input_: Mapping[str, Any]) -> list[dict[str, Any]]:
  """proposeSendLines: the registration rows of an invoice send (accrual method), or for a credit note the reversal.

  Debit  1510 Kundfordringar [total incl VAT, minus ROT/RUT]
  Debit  1513 Skatteverket   [ROT/RUT per item]
  Credit 30xx Försäljning    [subtotal per rate and account]
  Credit 26xx Utgående moms  [VAT per rate]

  deductionBookedSek: for a credit note of a kontantmetod ROT/RUT invoice on the two steps, the kronor of
  Skatteverket's share its payout booked, 0 before any (getDeductionShareBookedByPayout). The credit reverses the
  customer's share and that part, as issueCreditNote books it.
  """
  invoice = input_["invoice"]
  entity_type = input_["entityType"]

  # Existing informational rows are never a valid source for an invoice-level amount: an all-text invoice gets no
  # proposal rather than a debit-only entry.
  items = invoice.get("items") or []
  if len(items) > 0 and all(item.get("line_type") == "text" for item in items):
    return []

  try:
    lines = (
      build_credit_note_lines(invoice, entity_type, None, {"deductionBookedSek": input_.get("deductionBookedSek")})
      if invoice.get("credited_invoice_id")
      else build_invoice_registration_lines(invoice, entity_type)
    )
  except InvoiceFxRateMissingError:
    # A foreign invoice with no SEK source: no proposal, the dialog hides the preview (the send is refused).
    return []

  # A zero row books nothing anyone can read and must not become a blank row in the preview.
  return [
    to_form_line(line) for line in lines if round_ore_double(to_double(line["debit_amount"])) != 0 or round_ore_double(to_double(line["credit_amount"])) != 0
  ]
