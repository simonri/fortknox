"""Konstaterad kundförlust (port of src/lib/customer-loss/confirmed.ts; build spec 4.2 G, product decision F3).

The claim leaves the books: Dr 6351 for the open part net of VAT, Dr the output VAT accounts for the open VAT per account (ML 8 kap 16 §
lowers the beskattningsunderlag, 7 kap 43 § the output tax, in the period the loss is booked under god redovisningssed, 7 kap 44 §),
Cr 1510 for the open part, and any befarad reserve still held comes back (Dr 1519 / Cr 6352). The invoice becomes 'written_off'. The
momsdeklaration lowers ruta 05 by the recorded per-rate bases.

A konstaterad loss needs evidence that the customer cannot pay (konkursbesked, beslut från Kronofogden, ...): BFL 5 kap 6 § underlag. The
document is linked to the voucher, which also keeps it from deletion for the retention period.

Under kontantmetoden an invoice that never reached the ledger as a fordran gets no voucher: nothing was booked, no VAT was reported. The
decision and the status are still recorded.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.document_service import link_to_journal_entry
from api.bookkeeping.link_stamp import link_basis_columns
from api.invoices.collections_rows import failure_text, read_row
from api.invoices.customer_loss_amounts import confirmed_lines, total_vat
from api.invoices.customer_loss_eligibility import open_claim_on_ledger, open_claim_refusal
from api.invoices.customer_loss_errors import CustomerLossOutcome, refused
from api.invoices.customer_loss_record import Decision, book_decision
from api.invoices.customer_loss_state import CustomerLossState, load_customer_loss_state
from api.invoices.customer_loss_text import decision_description, invoice_label
from api.money import round_ore

log = structlog.get_logger("customer-loss/confirmed")


@dataclass(frozen=True, slots=True)
class ConfirmedPlan:
  amount: Decimal
  net: Decimal
  vat: Decimal
  shares: Sequence[Mapping[str, Any]]
  reserve_released: Decimal
  # None: a never-booked kontantmetod invoice, no voucher.
  lines: Sequence[Mapping[str, Any]] | None


def plan_confirmed(state: CustomerLossState) -> ConfirmedPlan:
  """What a konstaterad decision books for an open claim that passed open_claim_refusal()."""
  if not state.booked:
    amount = state.invoice["remaining_amount"]
    return ConfirmedPlan(amount=amount, net=amount, vat=Decimal(0), shares=[], reserve_released=Decimal(0), lines=None)
  claim = open_claim_on_ledger(state)
  if claim is None:
    raise ValueError("customer loss: plan_confirmed needs a claim that passed open_claim_refusal")
  vat = total_vat(claim.shares)
  return ConfirmedPlan(
    amount=claim.amount,
    net=round_ore(claim.amount - vat),
    vat=vat,
    shares=claim.shares,
    reserve_released=state.reserve,
    lines=confirmed_lines(
      amount=claim.amount, shares=claim.shares, reserve=state.reserve, receivable_account=state.receivable_account, tag=invoice_label(state.invoice)
    ),
  )


async def record_confirmed_loss(session: AsyncSession, company_id: Any, user_id: Any, params: dict[str, Any]) -> CustomerLossOutcome:
  """recordConfirmedLoss({invoiceId, entryDate, reason, decidedBy, evidenceDocumentId})."""
  document_id = params.get("evidenceDocumentId")
  if not document_id:
    return refused("CUSTOMER_LOSS_EVIDENCE_REQUIRED")
  evidence = await read_row(
    session,
    "SELECT journal_entry_id FROM document_attachments WHERE company_id = CAST(:c AS uuid) AND id = CAST(:d AS uuid)",
    c=str(company_id),
    d=str(document_id),
  )
  if evidence is None:
    return refused("CUSTOMER_LOSS_EVIDENCE_NOT_FOUND")

  state = await load_customer_loss_state(session, company_id, params["invoiceId"])
  if state is None:
    return refused("CUSTOMER_LOSS_INVOICE_NOT_FOUND")
  refusal = open_claim_refusal(state)
  if refusal:
    return refused(refusal)
  plan = plan_confirmed(state)
  outcome = await book_decision(
    session,
    company_id,
    user_id,
    Decision(
      state=state,
      kind="confirmed",
      entry_date=params["entryDate"],
      description=decision_description("Konstaterad kundförlust", invoice_label(state.invoice), params["reason"]),
      lines=plan.lines,
      amount=plan.amount,
      net=plan.net,
      vat=plan.vat,
      shares=plan.shares,
      reserve_released=plan.reserve_released,
      evidence_document_id=str(document_id),
      reason=params["reason"],
      decided_by=params["decidedBy"],
    ),
  )
  # The evidence becomes the voucher's underlag, unless it already belongs to another voucher (a konkursbesked filed elsewhere stays where
  # it is; the decision row still names it).
  if outcome["ok"] and outcome["journalEntryId"] and not evidence["journal_entry_id"]:
    try:
      await link_to_journal_entry(session, company_id, str(document_id), outcome["journalEntryId"], link_basis_columns("user_created"))
    except Exception as error:
      log.exception(
        "evidence not linked to the konstaterad voucher",
        error=failure_text(error),
        companyId=str(company_id),
        invoiceId=str(params["invoiceId"]),
        journalEntryId=outcome["journalEntryId"],
        documentId=str(document_id),
      )
  return outcome
