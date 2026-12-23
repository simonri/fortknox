"""The business events of the ROT/RUT verifikat (husavdrag under fakturamodellen, HUSFL 2009:194), for the posting port (port
of src/lib/bookkeeping/rot-rut-business-events.ts): Skatteverket's payout of one or several begäran against 1513
(se.rot_rut.payout_received), the refused share booked back onto the customers' 1510 (se.rot_rut.reclaimed), and a
migrated invoice's deduction moved from 1510 to 1513 (se.rot_rut.reclassified). Pure: built only while POSTING_EVENTS is
shadow or strict, never while it is off.

A begäran has no typed handle, so the payout and the reclaim carry no subject (the verifikat's source_id names the
begäran); they name no party either: Skatteverket has no counterparty row, and one begäran spans the invoices of several
customers. The reclassification is one invoice's: the invoice is its subject; it moves the deduction between two of the
company's own receivable accounts and names no party. Amounts are kronor magnitudes (1513 is a kronor account): the
payout as it reached the bank, the refused share, the deduction moved. No moms, except a kontantmetod payout that books
the second step of a ROT/RUT invoice (its 26xx lines). The lines come from rot_rut_entries, rule source se.rot-rut-lines.

A key the TS left undefined is absent from `evidence`.
"""

from typing import Any, TypedDict

from api.bookkeeping import posting_port
from api.bookkeeping.link_basis import LinkBasisColumns
from api.money import Number


class RotRutPostingContext(TypedDict, total=False):
  """What a door saw when it posted a ROT/RUT verifikat: `link_basis` the basis resolved in its request, `bank_line` that
  the payout was matched from a bank line (money into the business)."""

  link_basis: LinkBasisColumns | None
  bank_line: bool


def _event(
  kind: str, occurred_on: str, amount: Number, context: RotRutPostingContext | None, *, vat: Number = 0, invoice_id: str | None = None
) -> dict[str, Any]:
  context = context or {}
  basis = context.get("link_basis")
  link_evidence = basis["link_evidence"] if basis else None
  evidence = {
    "direction": "in" if context.get("bank_line") else None,
    "link_basis": basis["link_basis"] if basis else None,
    "link_evidence": link_evidence,
  }
  return {
    "kind": kind,
    "category": None,
    "occurredOn": occurred_on,
    **({"subject": {"type": "invoice", "id": invoice_id}} if invoice_id is not None else {}),
    "currency": "SEK",
    "amount": abs(amount),
    "amountSek": abs(amount),
    "taxAmounts": [{"tax": "vat", "treatment": None, "amount_sek": vat}] if vat > 0 else [],
    "evidence": {key: value for key, value in evidence.items() if value is not None},
    "pendingOperationId": (link_evidence or {}).get("pending_operation_id"),
    "mappingVersion": posting_port.mapping_version("rotRut"),
    "jurisdiction": "SE",
  }


def rot_rut_payout_business_event(
  *, payment_date: str, amount: Number, recognised_vat_sek: Number | None = None, context: RotRutPostingContext | None = None
) -> dict[str, Any]:
  """rotRutPayoutBusinessEvent: Skatteverket's payout of one or several begäran, dated the payment, the kronor that reached
  the bank. Under kontantmetoden it can also be the second step of a ROT/RUT invoice: the moms it books
  (recognised_vat_sek)."""
  return _event("se.rot_rut.payout_received", payment_date, amount, context, vat=abs(recognised_vat_sek or 0))


def rot_rut_reclaim_business_event(*, booking_date: str, amount: Number, context: RotRutPostingContext | None = None) -> dict[str, Any]:
  """rotRutReclaimBusinessEvent: the refused share of a begäran booked back onto the customers, dated the reclaim voucher."""
  return _event("se.rot_rut.reclaimed", booking_date, amount, context)


def rot_rut_reclassification_business_event(
  *, invoice_id: str, booking_date: str, amount: Number, context: RotRutPostingContext | None = None
) -> dict[str, Any]:
  """rotRutReclassificationBusinessEvent: a migrated invoice's deduction moved from 1510 to 1513, dated the run day: the
  invoice is the subject."""
  return _event("se.rot_rut.reclassified", booking_date, amount, context, invoice_id=invoice_id)
