"""Återvunnen kundförlust (port of src/lib/customer-loss/recovered.ts; build spec 4.2 H, product decision F3).

A payment on a written-off claim is income, never a silent reopening of the invoice: Dr the account the money reached / Cr 3950 Återvunna,
tidigare avskrivna kundfordringar for the net, and Cr the output VAT accounts for the VAT the write-off took off (ML 7 kap 43 §: the tax is
reported again when the payment comes). The VAT share follows the written-off VAT per account pro rata, and the recovery that reaches the
written-off amount takes the exact remainder, so every recovery together reports back the written-off VAT to the öre. The momsdeklaration
raises ruta 05 again by the recorded bases.

While the invoice's collection case is open, a payment straight to the company is refused here: the agency must hear of it (it would
otherwise go on pursuing the customer for money already paid), and only the case knows how to tell it. The case is closed or withdrawn
first. A payment the agency itself collected and reported (collected_payments) passes fromCollectedPayment, debits the connection's
clearing account and is booked while the case is open, with its payment record as the decision's underlag.

The status stays 'written_off'. A claim that never reached the ledger (kontantmetoden) has no write-off voucher to recover from: its
payment is an ordinary sale (CUSTOMER_LOSS_RECOVERY_NOT_BOOKED).
"""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.settlement_account import resolve_primary_bank_account
from api.invoices.customer_loss_amounts import RecoveryPlan, live_rows, recovery_closing_amounts, recovery_left, recovery_lines, recovery_shares, total_vat
from api.invoices.customer_loss_errors import CustomerLossOutcome, refused
from api.invoices.customer_loss_record import Decision, book_decision
from api.invoices.customer_loss_state import CustomerLossState, load_customer_loss_state
from api.invoices.customer_loss_text import decision_description, invoice_label
from api.money import round_ore

log = structlog.get_logger("customer-loss/recovered")


@dataclass(frozen=True, slots=True)
class RecoveryRefused:
  """planRecovery's `{ ok: false, left }`: more than the claim has left."""

  left: Decimal


def plan_recovery(confirmed: Mapping[str, Any], state: CustomerLossState, received_amount: Decimal) -> RecoveryPlan | RecoveryRefused:
  """What a recovery of `received_amount` books on a written-off claim, or the amount left when it is more than the claim has. A payment
  of what the invoice asked for closes the claim (recovery_closing_amounts): it takes what is left, every written-off VAT öre is reported
  again, and the öre between the two goes to 3740 (recovery_lines)."""
  received = round_ore(received_amount)
  prior = [r for r in live_rows(state.rows) if r["kind"] == "recovered"]
  left = recovery_left(confirmed, prior)
  closing = recovery_closing_amounts(left=left, total=state.invoice["total"], basis=state.basis, to_pay_rounding=state.to_pay_rounding)
  amount = left if received in closing else received
  if received <= 0 or amount > left:
    return RecoveryRefused(left)
  shares, _ = recovery_shares(confirmed, prior, amount)
  vat = total_vat(shares)
  return RecoveryPlan(amount=amount, received=received, net=round_ore(amount - vat), vat=vat, shares=shares)


async def record_recovered_loss(session: AsyncSession, company_id: Any, user_id: Any, params: dict[str, Any]) -> CustomerLossOutcome:
  """recordRecoveredLoss({invoiceId, amount, entryDate, reason, decidedBy, paymentAccount?, fromCollectedPayment?, evidenceDocumentId?}).
  No paymentAccount: the money reached the company's primary bank account."""
  state = await load_customer_loss_state(session, company_id, params["invoiceId"])
  if state is None:
    return refused("CUSTOMER_LOSS_INVOICE_NOT_FOUND")
  if state.invoice["status"] != "written_off" or state.confirmed is None:
    return refused("CUSTOMER_LOSS_NOT_WRITTEN_OFF")
  if not state.confirmed["journal_entry_id"]:
    return refused("CUSTOMER_LOSS_RECOVERY_NOT_BOOKED")
  if state.latest_case is not None and state.latest_case["is_open"] and not params.get("fromCollectedPayment"):
    return refused("CUSTOMER_LOSS_RECOVERY_CASE_OPEN")

  plan = plan_recovery(state.confirmed, state, params["amount"])
  if isinstance(plan, RecoveryRefused):
    return refused("CUSTOMER_LOSS_RECOVERY_EXCEEDS", {"left": plan.left})
  label = invoice_label(state.invoice)
  payment_account = params.get("paymentAccount")
  if payment_account is None:
    payment_account = await resolve_primary_bank_account(session, company_id, log)

  return await book_decision(
    session,
    company_id,
    user_id,
    Decision(
      state=state,
      kind="recovered",
      entry_date=params["entryDate"],
      description=decision_description("Återvunnen kundförlust", label, params["reason"]),
      lines=recovery_lines(plan, payment_account=payment_account, tag=label),
      amount=plan.amount,
      net=plan.net,
      vat=plan.vat,
      shares=plan.shares,
      evidence_document_id=params.get("evidenceDocumentId"),
      reason=params["reason"],
      decided_by=params["decidedBy"],
    ),
  )
