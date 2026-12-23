"""src/lib/invoices/credit-note-refund-plan.ts (ported early by invoicing.delta.03): what a customer has tillgodo on a
kreditfaktura, and whether its refund can be recorded (follow-up of crm#1435). Pure: the credit note page shows
"Registrera återbetalning" by the same rule the doors refuse by.

A credit note's verifikat credits 1510 for the whole credit (Cr 1510, Dr 30xx/26xx, ML 2023:200 17 kap 22-23 §§), in both
accounting methods once the original reached the ledger. When the original was paid, that credit is money owed back to
the customer: 1510 stands negative and the kundreskontra lists the credit note as a negative open item until the refund
(Dr 1510 / Cr the bank account) clears it.

The refund is recorded on the credit note itself, the way a payment is recorded on an invoice: an invoice_payments row
(negative, like the credit note's own total) and paid_amount moved by the same amount, so every reskontra reader nets the
credit note to zero exactly when 1510 does. Its status stays 'sent': invoices_credit_note_not_paid keeps credit notes out
of the payment states that ROT/RUT payouts, invoice.paid and the paid stamp read."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.bookkeeping.ore_rounding import booked_ore_rounding
from api.currency.currency_utils import is_ledger_currency
from api.money import ORE_ROUNDING_ACCOUNT, ORE_TOLERANCE, Number, round_ore, to_double

# Why this door cannot record the refund (it is then booked as a verifikat of its own, Dr 1510 / Cr the bank account):
# - not_issued: a draft or cancelled credit note credited nothing.
# - not_booked: the credit note has no verifikat, so 1510 holds no credit to clear (kontantmetoden with an unpaid
#   original, or an older credit note whose reversal is missing: complete its bookkeeping first).
# - foreign_currency: the refund would carry an exchange difference against the credit's booked kronor.
# - rot_rut: part of the credit belongs to Skatteverket (1513), not to the customer.
# - no_original: the credited invoice could not be read.
type CreditNoteRefundUnsupportedReason = Literal["not_issued", "not_booked", "foreign_currency", "rot_rut", "no_original"]

REFUNDABLE_CREDIT_NOTE_STATUSES: tuple[str, ...] = ("sent", "overdue")
"""The statuses an issued credit note rests in."""

RECEIVABLE_ACCOUNT: str = resolve_account_role(PINNED_JURISDICTION, "accounts_receivable")
"""The receivable the credit note's verifikat credits and the refund debits: 1510."""


@dataclass(frozen=True, slots=True)
class CreditNoteRefundPlan:
  """`owed`: kronor still to pay back; `refunded`: what earlier refunds recorded; `settles_credit`: paying owed back
  settles the credit note's whole open credit (the original is settled), so the refund is the last one."""

  owed: Decimal
  refunded: Decimal
  settles_credit: bool


@dataclass(frozen=True, slots=True)
class RefundRefusal:
  """A registry code with its details, or a thrown `error` (BOOKKEEPING_ERROR, DB_ERROR)."""

  code: str
  details: dict[str, Any] | None = None
  error: BaseException | None = None


def _num(value: Any) -> float:
  return to_double(value) if value is not None and value != "" else 0.0


def credit_note_refunded_amount(credit_note: Mapping[str, Any]) -> Decimal:
  """What was paid back on a credit note, in kronor. Only the refund door pays one back and it takes linked notes only:
  the paid_amount of a note imported without a link is the provider's netting, no refund anyone made."""
  return round_ore(-_num(credit_note.get("paid_amount"))) if credit_note.get("credited_invoice_id") else Decimal(0)


def plan_credit_note_refund(
  credit_note: Mapping[str, Any], original: Mapping[str, Any] | None, credit_used: Number = 0
) -> CreditNoteRefundPlan | RefundRefusal:
  """The refund still owed on a credit note.

  Both documents are read the reskontra's way, outstanding = total - paid_amount: the original's open remainder and the
  credit note's open credit (negative) net to what the customer has tillgodo from this pair. The credit an earlier
  set-off used (`credit_used`) is no longer the customer's. A refund never exceeds the credit note's own open credit.

    original 10 000 paid in full, credited:    owed 10 000
    original 10 000 paid 7 000, credited:      owed  7 000
    original unpaid, credited:                 owed      0
  """

  def unsupported(reason: CreditNoteRefundUnsupportedReason) -> RefundRefusal:
    return RefundRefusal("CREDIT_NOTE_REFUND_UNSUPPORTED", {"reason": reason})

  if credit_note.get("status") not in REFUNDABLE_CREDIT_NOTE_STATUSES:
    return unsupported("not_issued")
  if not credit_note.get("journal_entry_id"):
    return unsupported("not_booked")
  if not is_ledger_currency(credit_note.get("currency")):
    return unsupported("foreign_currency")
  if _num(credit_note.get("deduction_total")) > 0:
    return unsupported("rot_rut")
  if not original:
    return unsupported("no_original")

  paid = _num(credit_note.get("paid_amount"))
  refunded = round_ore(-paid) + 0  # a -0 (nothing refunded) reads 0
  credit_open = to_double(round_ore(_num(credit_note["total"]) - paid + to_double(credit_used)))
  original_open = to_double(round_ore(_num(original["total"]) - _num(original.get("paid_amount"))))
  owed = round_ore(min(-credit_open, -(original_open + credit_open)))
  if not owed > ORE_TOLERANCE:
    return RefundRefusal("CREDIT_NOTE_REFUND_NOTHING_OWED", {"refunded": refunded, "credit_used": credit_used})
  return CreditNoteRefundPlan(owed=owed, refunded=refunded, settles_credit=round_ore(to_double(owed) + credit_open) == 0)


def credit_note_booked_ore(total: Any, lines: Sequence[Mapping[str, Any]]) -> Decimal:
  """The öresavrundning a kreditfaktura's own verifikat booked: its total against what that verifikat credited 1510, when
  the gap is inside the öre band (booked_ore_rounding) and is exactly what the same verifikat booked on 3740. A credit of
  999,75 issued as Cr 1510 1 000 / Dr 3740 0,25 (the mirror of an original whose issue verifikat booked its rounding, the
  way Fortnox books it) is 0,25; one issued as Cr 1510 1 000 / Cr 3740 0,25 on a credit of 1 000,25 is -0,25. 0 when the
  verifikat booked no öre, or when 1510 and 3740 disagree: then the refund pays back the credit note's own figure."""
  receivable = 0.0
  ore = 0.0
  for line in lines:
    net = _num(line.get("debit_amount")) - _num(line.get("credit_amount"))
    if line["account_number"] == RECEIVABLE_ACCOUNT:
      receivable += net
    elif line["account_number"] == ORE_ROUNDING_ACCOUNT:
      ore += net
  booked = booked_ore_rounding(round_ore(_num(total)), round_ore(receivable))
  return booked if booked != 0 and booked == round_ore(ore) else Decimal(0)


def refund_ledger_amount(owed: Decimal, settles_credit: bool, booked_ore: Decimal) -> Decimal:
  """What the refund takes off 1510 when it pays `owed` back.

  The kundreskontra reads the credit note at its total, but when the credit note's own verifikat booked its
  öresavrundning, 1510 was credited the rounded figure: Cr 1510 1 000 for a credit of 999,75, which is also what the
  customer paid for the original. The refund that settles the whole open credit pays that figure back, so nothing is left
  on 1510 and the öre on 3740 stands as the credit note booked it. A part refund pays its own kronor and leaves the öre
  for the last one.

    credit 999,75 booked Cr 1510 1 000 / Dr 3740 0,25, original paid:  1 000
    the same after a part refund of 400:                                  600
    a credit note that booked no öre:                                    owed

  Never below zero: when earlier refunds already took all of what 1510 carries, nothing more is paid out."""
  if not settles_credit or booked_ore == 0:
    return owed
  amount = round_ore(owed + booked_ore)
  return amount if amount > ORE_TOLERANCE else Decimal(0)
