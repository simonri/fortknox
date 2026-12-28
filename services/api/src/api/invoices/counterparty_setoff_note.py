"""Kvittningsavräkning (port of src/lib/invoices/counterparty-setoff/note-pdf.tsx): the underlag of a set-off verifikat.

The verifikat refers to both invoices (BFL 5 kap 7 §); this note states the set-off itself as an egen verifikation: who the two parties
are, which invoices were settled against each other, for how much, what each is left with and who pays the net. It doubles as the
set-off notice to send to the counterparty.

Swedish only on purpose, like every underlag (räkenskapsinformation).
"""

import re
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from api.bookkeeping.ore_rounding import ORE_ROUNDING_ACCOUNT
from api.common.js_error import js_slice
from api.common.pdf.number_text import pdf_amount
from api.common.pdf.render import render_pdf
from api.invoices.counterparty_setoff_plan import SetoffNet
from api.money import round_ore

_TEMPLATES = Path(__file__).parent / "templates"
_NOT_LETTER_OR_DIGIT = re.compile(r"[\W_]+")
_ZERO = Decimal(0)


@dataclass(frozen=True, slots=True)
class SetoffNoteInvoice:
  number: str | None
  invoice_date: str
  total: Decimal
  remaining_before: Decimal
  remaining_after: Decimal
  applied: Decimal | None = None
  """What the set-off settled on the invoice (PlannedInvoice.applied). It differs from the receivable line when the invoice's own
  verifikat booked the öresavrundning; omitted, the receivable line."""


@dataclass(frozen=True, slots=True)
class SetoffNoteSupplierInvoice:
  number: str | None
  arrival_number: int | None
  invoice_date: str
  total: Decimal
  remaining_before: Decimal
  remaining_after: Decimal


@dataclass(frozen=True, slots=True)
class SetoffNoteInput:
  company_name: str | None
  company_org_number: str | None
  counterparty_name: str | None
  counterparty_org_number: str | None
  setoff_date: str
  voucher_label: str | None
  """e.g. "A123" once booked."""
  amount: Decimal
  invoice: SetoffNoteInvoice
  supplier_invoice: SetoffNoteSupplierInvoice
  net: SetoffNet
  receivable_account: str | None
  payable_account: str | None
  note: str | None
  generated_at: str
  ore_rounding: Decimal = _ZERO
  """The öresavrundning the set-off's verifikat books on 3740, as the booking answered it: > 0 Dr, < 0 Cr, 0 none. The receivable line
  then clears amount + ore_rounding."""


def setoff_note_filename(setoff_date: str, invoice_number: str | None) -> str:
  number = js_slice(_NOT_LETTER_OR_DIGIT.sub("_", invoice_number or "").strip("_"), 40)
  return f"Kvittningsavrakning_{setoff_date}{f'_{number}' if number else ''}.pdf"


def supplier_invoice_label(number: str | None, arrival_number: int | None) -> str:
  """The supplier invoice as the note names it: its printed number, else its löpnummer."""
  if number:
    return number
  return f"ankomstnr {arrival_number}" if arrival_number is not None else ""


def _net_sentence(note: SetoffNoteInput) -> str:
  amount = f"{pdf_amount(note.net.amount)} kr"
  us = note.company_name if note.company_name is not None else "Vi"
  them = note.counterparty_name if note.counterparty_name is not None else "motparten"
  if note.net.direction == "we_pay":
    return f"Efter kvittningen återstår {amount} som {us} betalar till {them}."
  if note.net.direction == "they_pay":
    return f"Efter kvittningen återstår {amount} som {them} betalar till {us}."
  return "Efter kvittningen återstår inget att betala mellan fakturorna."


def setoff_note_context(note: SetoffNoteInput) -> dict[str, Any]:
  """What the template shows besides the input itself."""
  ore = note.ore_rounding
  receivable_credit = round_ore(note.amount + ore)
  invoice_settled = note.invoice.applied if note.invoice.applied is not None else receivable_credit
  return {
    "note": note,
    "ore": ore,
    "ore_account": ORE_ROUNDING_ACCOUNT,
    "receivable_credit": receivable_credit,
    "invoice_settled": invoice_settled,
    # The öre the invoice's own verifikat booked on 3740: the set-off cleared what 151x carries, and the invoice row settles its
    # remainder.
    "issue_ore": round_ore(receivable_credit - invoice_settled),
    "debit_sum": round_ore(note.amount + max(ore, _ZERO)),
    "credit_sum": round_ore(receivable_credit + max(-ore, _ZERO)),
    "supplier_label": supplier_invoice_label(note.supplier_invoice.number, note.supplier_invoice.arrival_number),
    "net_sentence": _net_sentence(note),
    "money": pdf_amount,
  }


async def render_setoff_note(note: SetoffNoteInput) -> bytes:
  return await render_pdf("setoff_note.html", setoff_note_context(note), [_TEMPLATES])
