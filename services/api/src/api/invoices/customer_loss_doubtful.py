"""Befarad kundförlust (port of src/lib/customer-loss/doubtful.ts; build spec 4.2 F and F2, product decision F3).

A befarad loss is a valuation reserve on the receivable: Dr 6352 / Cr 1519 for the open part of the claim net of its VAT. The claim still
stands and collection goes on, so the invoice keeps its status, and VAT is untouched until the loss is konstaterad (ML 8 kap 16 § needs a
konstaterad loss).

Only an invoice that reached the ledger as a fordran gets a reserve: under kontantmetoden an unpaid invoice was never booked, so there is
nothing to value (an invoice carried over a year-end is booked by its carry voucher and does get one).

When a payment or a credit makes part of the reserve unnecessary, the excess comes back (Dr 1519 / Cr 6352, kind reversed_doubtful) in the
same run as the payment: release_doubtful_reserve.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices.collections_rows import failure_text, read_row
from api.invoices.customer_loss_amounts import (
  OpenClaim,
  doubtful_lines,
  reserve_release_lines,
  reserve_target,
  shares_of_reserve,
  total_vat,
  vat_shares_of_part,
)
from api.invoices.customer_loss_eligibility import open_claim_on_ledger, open_claim_refusal
from api.invoices.customer_loss_errors import CustomerLossOutcome, refused
from api.invoices.customer_loss_record import Decision, book_decision
from api.invoices.customer_loss_state import CustomerLossState, load_customer_loss_state
from api.invoices.customer_loss_text import decision_description, invoice_label
from api.invoices.matchable_statuses import is_owed_invoice_status
from api.money import round_ore, sum_ore

log = structlog.get_logger("customer-loss/doubtful")


@dataclass(frozen=True, slots=True)
class DoubtfulPlan:
  # The reserve to book now: the open part net of VAT, less any reserve already held.
  reserve: Decimal
  amount: Decimal
  vat: Decimal
  shares: Sequence[Mapping[str, Any]]
  lines: Sequence[Mapping[str, Any]]


def plan_doubtful(state: CustomerLossState) -> DoubtfulPlan | CustomerLossOutcome:
  """What a befarad decision would book on the invoice now, or the refusal."""
  refusal = open_claim_refusal(state)
  if refusal:
    return refused(refusal)
  if not state.booked:
    return refused("CUSTOMER_LOSS_DOUBTFUL_NOT_BOOKED")
  claim = open_claim_on_ledger(state)
  if claim is None:
    return refused("CUSTOMER_LOSS_LEDGER_MISMATCH")
  target = reserve_target(claim)
  to_book = round_ore(target - state.reserve)
  if to_book <= 0:
    return refused("CUSTOMER_LOSS_ALREADY_RESERVED", {"reserve": state.reserve})
  # The VAT that rides on the reserved part: informational (a reserve never moves VAT), recorded so the row reads amount = net + VAT like
  # the others.
  shares = claim.shares if to_book == target else shares_of_reserve(claim.shares, to_book, target)
  vat = total_vat(shares)
  return DoubtfulPlan(reserve=to_book, amount=sum_ore([to_book, vat]), vat=vat, shares=shares, lines=doubtful_lines(to_book, invoice_label(state.invoice)))


async def record_doubtful_loss(session: AsyncSession, company_id: Any, user_id: Any, params: dict[str, Any]) -> CustomerLossOutcome:
  """recordDoubtfulLoss({invoiceId, entryDate, reason, decidedBy})."""
  state = await load_customer_loss_state(session, company_id, params["invoiceId"])
  if state is None:
    return refused("CUSTOMER_LOSS_INVOICE_NOT_FOUND")
  plan = plan_doubtful(state)
  if not isinstance(plan, DoubtfulPlan):
    return plan
  return await book_decision(
    session,
    company_id,
    user_id,
    Decision(
      state=state,
      kind="doubtful",
      entry_date=params["entryDate"],
      description=decision_description("Befarad kundförlust", invoice_label(state.invoice), params["reason"]),
      lines=plan.lines,
      amount=plan.amount,
      net=plan.reserve,
      vat=plan.vat,
      shares=plan.shares,
      reason=params["reason"],
      decided_by=params["decidedBy"],
    ),
  )


async def release_doubtful_reserve(session: AsyncSession, company_id: Any, user_id: Any, params: dict[str, Any]) -> CustomerLossOutcome | None:
  """releaseDoubtfulReserve({invoiceId, entryDate (of the payment or credit), decidedBy, reason}): release the part of a befarad reserve
  the invoice no longer needs. None when nothing is held or nothing is in excess. Runs whatever CUSTOMER_LOSS_ENABLED says: it keeps the
  books right for a reserve already booked."""
  state = await load_customer_loss_state(session, company_id, params["invoiceId"])
  if state is None or state.reserve <= 0:
    return None
  release = round_ore(state.reserve - _reserve_still_needed(state))
  if release <= 0:
    return None
  label = invoice_label(state.invoice)
  return await book_decision(
    session,
    company_id,
    user_id,
    Decision(
      state=state,
      kind="reversed_doubtful",
      entry_date=params["entryDate"],
      description=decision_description("Återförd befarad kundförlust", label, params["reason"]),
      lines=reserve_release_lines(release, label),
      amount=release,
      net=release,
      vat=Decimal(0),
      shares=[],
      reason=params["reason"],
      decided_by=params["decidedBy"],
    ),
  )


def _reserve_still_needed(state: CustomerLossState) -> Decimal:
  remaining = state.invoice["remaining_amount"]
  if not (state.booked and is_owed_invoice_status(state.invoice["status"]) and remaining > 0):
    return Decimal(0)
  # A claim the ledger and the reskontra disagree on keeps its reserve to the reskontra's remaining amount, as before.
  return reserve_target(open_claim_on_ledger(state) or OpenClaim(remaining, vat_shares_of_part(state.open_vat, state.basis, remaining)))


async def release_doubtful_reserve_after_change(session: AsyncSession, company_id: Any, user_id: Any, params: dict[str, Any]) -> None:
  """releaseDoubtfulReserveAfterChange({invoiceId, entryDate, trigger: 'payment' | 'credit_note'}): the hook the payment and credit paths
  call after what they wrote. Releases any excess reserve and never raises (the payment already stands): what the release wrote is undone
  then. A refusal (a locked period, say) is logged loudly; the reserve then stays until the next payment, the konstaterad decision or a
  manual voucher."""
  context = {"companyId": str(company_id), "invoiceId": str(params["invoiceId"]), "trigger": params["trigger"]}
  try:
    async with session.begin_nested():
      # One indexed read on every payment: only an invoice with a kundförlust decision goes on to the full release.
      decided = await read_row(
        session,
        "SELECT id FROM invoice_write_offs WHERE company_id = CAST(:c AS uuid) AND invoice_id = CAST(:i AS uuid) LIMIT 1",
        c=str(company_id),
        i=str(params["invoiceId"]),
      )
      if decided is None:
        return
      outcome = await release_doubtful_reserve(
        session,
        company_id,
        user_id,
        {
          "invoiceId": params["invoiceId"],
          "entryDate": params["entryDate"],
          "decidedBy": user_id,
          "reason": "Betalning efter befarad kundförlust" if params["trigger"] == "payment" else "Kreditering efter befarad kundförlust",
        },
      )
    if outcome is not None and not outcome["ok"]:
      log.error("befarad reserve not released after a change on the invoice", code=outcome["code"], **context)
  except Exception as error:
    log.exception("befarad reserve release failed", error=failure_text(error), **context)
