"""src/lib/invoices/uncredit-invoice.ts (ported early by invoicing.api.15): "Ångra kreditering" of a customer invoice, undoing
a credit whose kreditfaktura never reached the buyer. The supplier twin is uncredit_supplier_invoice
(api.supplier_invoices.manage); this one serves POST /invoices/{id}/uncredit.

Only while the credit note has not been given to the customer. A credit note is an ändringsfaktura, a document equated with
a faktura (ML 2023:200 17 kap 22 §); the buyer who has received one reverses its deduction of ingående skatt on it (7 kap 48
§). Once delivered it is the buyer's document too, so the seller cannot take it back alone: the claim comes back only with a
new invoice, and a delivered credit note is answered with the offer of a copy of the original. One the buyer never got
reduced no price: the seller's minskning of utgående skatt rests on a price reduction and the handling of 17 kap 22 § that
documents it (7 kap 43, 46 §§), so its verifikat is cancelled with a storno, the rättelse BFL 5 kap 5 § allows for a posted
verifikat.

Whether it reached the buyer (credit_note_delivery):

- delivered: an email the app sent or is sending, whatever the provider reported later (a bounce can come from a later hop
  while a recipient got it), or a credit note forwarded to the collection provider of the original's case: refused, the copy
  is the way;
- marked sent ("Markera som skickad", or the copy imported from the previous system): the person attests that it never
  reached the customer;
- nothing recorded (issued without a delivery, or an email that failed): allowed.

Peppol and the digital mailboxes never carry a credit note (both sends refuse one), so only invoice_deliveries can show one.

What it does:

- the credit's standing verifikat (the credit note's own, or the live correction of it) is cancelled with a storno through
  the posting port, dated on that verifikat's date, so its moms returns to the period it left; one stornoed by hand already,
  or never posted, needs none;
- the credit note is kept, with its number and archived PDF (BFL 7 kap; ML 17 kap 24 § p. 2: its löpnummer is never used
  again), as 'cancelled' with credit_undone_at: shown as Ångrad, out of the reskontra and the credit cap, never reopened as
  a draft;
- the original's status and remaining amount come back from what is paid on it (overdue is derived on every screen, never
  stored);
- invoice.uncredited records who undid it, the storno and on what the person relied that the customer never got the credit
  note.

Refused before anything is written, besides a delivered credit note: a refund recorded on the credit note (its verifikat is
stornoed first, which gives the credit back), a credit that ended more than its own verifikat (the original's
periodiseringar, a kundförlust decision), and an original whose credit is not one issued credit note. An invoice that is not
credited answers changed=False. A dry run reads and checks, and writes nothing.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import posting_port
from api.bookkeeping.correction_chain import live_entry_of
from api.bookkeeping.credit_note_state import is_credit_note_document
from api.bookkeeping.ledger_business_events import voucher_storno_business_event
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.rows import pg_row
from api.bookkeeping.service import CannotReverseNonPostedError, EntryAlreadyReversedError
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.dates import today_iso_stockholm
from api.common.port_stub import PortStub
from api.events.bus import event_bus
from api.events.types import InvoiceUncredited, event
from api.invoices.credit_note_refund_plan import REFUNDABLE_CREDIT_NOTE_STATUSES
from api.invoices.customer_share import invoice_customer_outstanding
from api.invoices.delivery_summaries import list_invoice_delivery_summaries
from api.invoices.rows import select_one
from api.invoices.service import OperationOutcome
from api.logging import Logger
from api.money import Number, to_double
from api.public_v1 import service as public_v1
from api.transactions.invoice_document_refusal import is_active_credit_note

type CreditNoteDelivery = Literal["delivered", "marked_sent", "none"]
"""What reached the buyer of a credit note, as far as the app knows."""


def _failed(error: BaseException, details: dict[str, Any] | None = None) -> OperationOutcome:
  return OperationOutcome(ok=False, code="UNKNOWN_ERROR", error=error, details=details)


def credit_note_delivery(deliveries: Sequence[Mapping[str, Any]], forwarded_to_collection: bool) -> CreditNoteDelivery:
  """Whether the credit note reached the buyer, from its delivery history ({channel, status}) and whether it was forwarded to
  a collection provider. Only a send that failed is no delivery: an email the app sent counts as delivered whatever the
  provider reported later, and one still on its way may arrive. A manual mark (or the copy imported from the previous
  system) says the person delivered it some other way: only they know."""
  if forwarded_to_collection:
    return "delivered"
  if any(d["channel"] == "email" and d["status"] != "failed" for d in deliveries):
    return "delivered"
  if any(d["channel"] != "email" and d["status"] in ("marked_sent", "sent") for d in deliveries):
    return "marked_sent"
  return "none"


@dataclass(frozen=True, slots=True)
class RestoredInvoice:
  status: Literal["sent", "partially_paid", "paid"]
  remaining_amount: Decimal


def _number(value: Number | None) -> float:
  return to_double(value) if value is not None else 0.0


def invoice_status_after_uncredit(original: Mapping[str, Any]) -> RestoredInvoice:
  """The status and remaining amount a credited invoice returns to once its credit is undone, from what is paid on it.

  A credit takes only an unpaid or a fully paid invoice and leaves paid_amount as it was, so this is the status it had:
  'paid' when the customer's share is covered, 'partially_paid' when part of it is, else 'sent' (every screen derives
  overdue from the due date). The remaining amount is the customer's share, net of a ROT/RUT deduction, floored at zero as
  the column is."""
  paid = _number(original.get("paid_amount"))
  outstanding = invoice_customer_outstanding(
    {
      "total": _number(original.get("total")),
      "deduction_total": original.get("deduction_total") or 0,
      "deduction_reclaimed_total": original.get("deduction_reclaimed_total") or 0,
    },
    paid,
  )
  remaining = max(Decimal(0), outstanding)
  if paid <= 0:
    return RestoredInvoice("sent", remaining)
  return RestoredInvoice("paid" if remaining <= 0 else "partially_paid", remaining)


@dataclass(frozen=True, slots=True)
class UncreditInvoiceResult:
  # The original after the undo (unchanged when changed=False).
  invoice: dict[str, Any]
  # False when the invoice was not credited (an idempotent no-op).
  changed: bool
  # The credit note kept as undone, when there was one.
  credit_note_id: str | None
  # The storno this call posted; None when none was needed.
  reversal_entry_id: str | None


async def _rows(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  async with session.begin_nested():
    return [pg_row(r) for r in (await session.execute(text(sql), params)).mappings()]


async def uncredit_invoice(
  session: AsyncSession,
  company_id: UUID,
  user_id: UUID,
  log: Logger,
  invoice_id: str,
  *,
  attest_not_delivered: bool = False,
  dry_run: bool = False,
) -> OperationOutcome:
  """`attest_not_delivered`: the person attests that a credit note marked as sent never reached the customer. Required only
  for one that is marked sent."""
  company = str(company_id)
  own = {"id": invoice_id, "c": company}
  try:
    originals = await _rows(session, "SELECT * FROM invoices WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)", own)
  except Exception as err:
    return _failed(err)
  if not originals:
    return OperationOutcome(ok=False, code="INVOICE_NOT_FOUND")
  original = originals[0]

  # Idempotent no-op: an invoice that is not credited, a credit note (it rests at 'sent', never 'credited') among them,
  # answers the row as it is.
  if original["status"] != "credited" or is_credit_note_document(original):
    if dry_run:
      return OperationOutcome(
        ok=True,
        dry_run=True,
        preview={"invoice_id": original["id"], "status": original["status"], "changed": False, "will": "change nothing: the invoice is not credited"},
      )
    return OperationOutcome(ok=True, data=UncreditInvoiceResult(original, changed=False, credit_note_id=None, reversal_entry_id=None))

  # The credit is undone only when it is one issued credit note: two (partial credits), one still a draft or an imported one
  # at rest in 'credited' is not a credit this restores. With no live one, a credit note already kept as undone is a run that
  # stopped before the original was restored: this one finishes it.
  try:
    credit_rows = await _rows(
      session,
      """
        SELECT id, invoice_number, status, journal_entry_id, paid_amount, creation_complete, credit_undone_at FROM invoices
         WHERE company_id = CAST(:c AS uuid) AND credited_invoice_id = CAST(:id AS uuid) AND (status <> 'cancelled' OR credit_undone_at IS NOT NULL)
      """,
      own,
    )
  except Exception as err:
    return _failed(err)
  credit_notes = [c for c in credit_rows if is_active_credit_note(c)] or [c for c in credit_rows if c["credit_undone_at"]]
  credit_note = credit_notes[0] if len(credit_notes) == 1 else None
  if credit_note is None or not (credit_note["credit_undone_at"] or credit_note["status"] in REFUNDABLE_CREDIT_NOTE_STATUSES):
    return OperationOutcome(ok=False, code="INVOICE_UNCREDIT_NOT_REVERSIBLE", details={"reason": "credit_note_state", "credit_notes": len(credit_notes)})
  credit_note_details = {"credit_note_id": credit_note["id"], "credit_note_number": credit_note["invoice_number"]}

  # A refund pays the credit back to the customer (refund_credit_note.py): while it stands the credit is settled, not
  # undoable. Its storno gives the credit note its paid amount back (payment sync).
  if abs(_number(credit_note["paid_amount"])) >= 0.005:
    return OperationOutcome(ok=False, code="INVOICE_UNCREDIT_REFUNDED", details=credit_note_details)

  # Each read fails closed: an unread delivery is not an absent one.
  try:
    deliveries = await list_invoice_delivery_summaries(session, company_id, credit_note["id"])
    forwards = await _rows(
      session,
      """
        SELECT id FROM collection_payment_forwards
         WHERE company_id = CAST(:c AS uuid) AND kind = 'credit_note' AND credit_invoice_id = CAST(:id AS uuid) AND forwarded_at IS NOT NULL LIMIT 1
      """,
      {"id": credit_note["id"], "c": company},
    )
    # The credit ended the original's periodiseringar and released a befarad kundförlust reserve: neither comes back with the
    # storno.
    schedules = await _rows(session, "SELECT id FROM accrual_schedules WHERE company_id = CAST(:c AS uuid) AND invoice_id = CAST(:id AS uuid) LIMIT 1", own)
    decisions = await _rows(session, "SELECT id FROM invoice_write_offs WHERE company_id = CAST(:c AS uuid) AND invoice_id = CAST(:id AS uuid) LIMIT 1", own)
  except Exception as err:
    return _failed(err)
  if schedules:
    return OperationOutcome(ok=False, code="INVOICE_UNCREDIT_NOT_REVERSIBLE", details={**credit_note_details, "reason": "accrual_schedules"})
  if decisions:
    return OperationOutcome(ok=False, code="INVOICE_UNCREDIT_NOT_REVERSIBLE", details={**credit_note_details, "reason": "customer_loss"})

  delivery = credit_note_delivery(deliveries, len(forwards) > 0)
  if delivery == "delivered":
    return OperationOutcome(ok=False, code="INVOICE_UNCREDIT_DELIVERED", details={**credit_note_details, "copy_from_invoice_id": original["id"]})
  attestation_required = delivery == "marked_sent"
  if attestation_required and not dry_run and not attest_not_delivered:
    return OperationOutcome(ok=False, code="INVOICE_UNCREDIT_ATTESTATION_REQUIRED", details=credit_note_details)

  # The credit's standing verifikat: the credit note's own, or the live correction of it after a rättelse. None when it is
  # stornoed already (by hand, or a run that stopped after its storno) or was never posted (kontantmetoden, an unpaid
  # original).
  standing_entry_id: str | None = None
  if credit_note["journal_entry_id"]:
    try:
      live = await live_entry_of(session, company_id, credit_note["journal_entry_id"])
    except Exception as err:
      return _failed(err)
    if live.exhausted:
      return _failed(RuntimeError("credit note verifikat: correction chain too long"))
    standing_entry_id = live.id

  restored = invoice_status_after_uncredit(original)

  if dry_run:
    return await _preview(session, company_id, original, credit_note_details, delivery, standing_entry_id, restored)

  reversal_entry_id: str | None = None
  if standing_entry_id:
    entry_id = standing_entry_id
    try:
      async with session.begin_nested():
        reversal = await posting_port.reverse_journal_entry(
          session,
          company_id,
          user_id,
          entry_id=entry_id,
          event=lambda: voucher_storno_business_event(entry_id=entry_id, occurred_on=today_iso_stockholm(), link_basis=link_basis_columns("user_created")),
          role="reversal",
        )
      reversal_entry_id = str(reversal["id"])
    except (CannotReverseNonPostedError, EntryAlreadyReversedError):
      # Stornoed since it was read (a concurrent undo): the rest follows. Anything else (a locked period, a missing account)
      # refuses with the engine's own answer, before the registers change.
      pass
    except PortStub:
      raise
    except Exception as err:
      return _failed(err)
  posted = {"reversal_entry_id": reversal_entry_id}

  # Compare-and-set on the issued statuses. Already undone (a concurrent or an earlier, interrupted run) is fine; anything else
  # changed under us.
  try:
    undone = await _rows(
      session,
      """
        UPDATE invoices SET status = 'cancelled', credit_undone_at = :now
         WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND status = ANY(:issued) RETURNING id
      """,
      {"id": credit_note["id"], "c": company, "now": datetime.now(UTC), "issued": list(REFUNDABLE_CREDIT_NOTE_STATUSES)},
    )
  except Exception as err:
    log.exception("uncredit: keeping the credit note as undone failed", invoiceId=invoice_id, creditNoteId=credit_note["id"])
    return _failed(err, posted)
  if not undone:
    now = await select_one(
      session,
      "SELECT credit_undone_at FROM invoices WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {"id": credit_note["id"], "c": company},
    )
    if not (now or {}).get("credit_undone_at"):
      return _failed(RuntimeError("credit note changed while its credit was undone"), posted)

  try:
    updated = await _rows(
      session,
      """
        UPDATE invoices SET status = :status, remaining_amount = :remaining
         WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND status = 'credited' RETURNING *
      """,
      {**own, "status": restored.status, "remaining": restored.remaining_amount},
    )
  except Exception as err:
    log.exception("uncredit: restoring the original failed", invoiceId=invoice_id)
    return _failed(err, posted)
  if not updated:
    # Restored by a concurrent run: answer the row as it is now.
    try:
      updated = await _rows(session, "SELECT * FROM invoices WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)", own)
    except Exception as err:
      return _failed(err)
    if not updated:
      return _failed(RuntimeError("invoice not found after uncredit"))
  invoice = updated[0]

  try:
    await event_bus.emit(
      event(
        InvoiceUncredited(
          invoice=invoice,
          credit_note_id=credit_note["id"],
          reversal_entry_id=reversal_entry_id,
          delivery_basis="attested_not_delivered" if attestation_required else "no_delivery",
          user_id=str(user_id),
          company_id=company,
        )
      ),
      session=session,
    )
  except PortStub:
    raise
  except Exception as err:
    # The undo stands; the books and both rows already say so.
    log.warning("invoice.uncredited emit failed after a completed undo", error=repr(err))

  return OperationOutcome(ok=True, data=UncreditInvoiceResult(invoice, changed=True, credit_note_id=credit_note["id"], reversal_entry_id=reversal_entry_id))


async def _preview(
  session: AsyncSession,
  company_id: UUID,
  original: Mapping[str, Any],
  credit_note_details: dict[str, Any],
  delivery: CreditNoteDelivery,
  standing_entry_id: str | None,
  restored: RestoredInvoice,
) -> OperationOutcome:
  """The dry run's answer once every check passed: what the undo would do."""
  storno: dict[str, Any] | None = None
  if standing_entry_id:
    try:
      entries = await _rows(
        session,
        "SELECT entry_date, voucher_series, voucher_number FROM journal_entries WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
        {"id": standing_entry_id, "c": str(company_id)},
      )
    except Exception as err:
      return _failed(err)
    if not entries:
      return _failed(RuntimeError("credit note verifikat not found"))
    entry = entries[0]
    # The storno is dated on the verifikat's own date: a locked or closed period refuses it at commit, so the preview refuses
    # it too.
    verdict = await public_v1.check_period_lock(session, company_id, entry["entry_date"])
    if verdict["locked"]:
      details: dict[str, Any] = {"reason": verdict.get("reason")}
      if verdict.get("fiscal_period_id"):
        details["fiscal_period_id"] = verdict["fiscal_period_id"]
      return OperationOutcome(ok=False, code="PERIOD_LOCKED", details={**details, "entry_date": entry["entry_date"]})
    storno = {"voucher": format_voucher(entry) if entry["voucher_number"] else None, "date": entry["entry_date"]}
  return OperationOutcome(
    ok=True,
    dry_run=True,
    preview={
      "invoice_id": original["id"],
      "invoice_number": original["invoice_number"],
      "changed": True,
      **credit_note_details,
      "delivery": delivery,
      "attestation_required": delivery == "marked_sent",
      "posts_storno": storno is not None,
      "credit_voucher": storno["voucher"] if storno else None,
      "storno_date": storno["date"] if storno else None,
      "restored_status": restored.status,
      "remaining_amount": restored.remaining_amount,
      "will": (
        "post a storno cancelling the credit note's verifikat, keep the credit note as undone and restore the invoice"
        if storno
        else "keep the credit note as undone and restore the invoice; no verifikat to cancel"
      ),
    },
  )
