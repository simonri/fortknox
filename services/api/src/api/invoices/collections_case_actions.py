"""Hand an invoice over to the collections provider, and act on its case (src/lib/collections/case-actions.ts,
invoicing.api.16).

Ported so far: what an escalation of a case is decided on (load_ledger_remaining, load_escalation_check, escalation_refusal).
hand_over_invoice and run_case_action are stubs (PLAN 4.10), needed by the invoice collection routes (invoicing.api.15): `deps` is
collections_case_routes.web_case_service_deps' answer. Answers and rows are mappings with the TypeScript's keys.
"""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import today_iso_stockholm
from api.common.port_stub import PortStub
from api.invoices.collections_bank_check import run_bank_check
from api.invoices.collections_eligibility import collection_claim
from api.invoices.collections_readiness import load_company_ore_rounding, load_handover_invoice
from api.invoices.collections_rows import Row
from api.invoices.collections_service_deps import CollectionsRefusal, refusal
from api.invoices.matchable_statuses import is_owed_invoice_status
from api.money import round_ore


@dataclass(frozen=True, slots=True)
class LedgerRemaining:
  """What the books say the customer still owes on a case invoice, with the invoice and its customer."""

  invoice: Row
  customer_row: Row | None
  # The customer's share still unpaid according to the books (0 once paid, credited or cancelled).
  ledger_remaining: Decimal


@dataclass(frozen=True, slots=True)
class EscalationCheck:
  """What an escalation of a case is decided on: what the books say is still owed, and the bank."""

  invoice: Row
  ledger_remaining: Decimal
  # What the provider last said is left of the principal; None before its first snapshot.
  provider_outstanding: Decimal | None
  # run_bank_check's answer.
  bank_check: Mapping[str, Any]


async def load_ledger_remaining(session: AsyncSession, company_id: Any, invoice_id: str) -> LedgerRemaining:
  """Raises HandoverNotFoundError without the invoice. The claim's own arithmetic (the printed amount less what was paid), the
  same the provider applies: comparing it with remaining_amount would read the öresavrundning as an unreported payment."""
  invoice, customer_row = await load_handover_invoice(session, company_id, invoice_id)
  owed = is_owed_invoice_status(invoice["status"]) and invoice["remaining_amount"] > 0
  remaining = collection_claim(invoice, await load_company_ore_rounding(session, company_id)).remaining if owed else Decimal(0)
  return LedgerRemaining(invoice=invoice, customer_row=customer_row, ledger_remaining=remaining)


async def load_escalation_check(
  session: AsyncSession, company_id: Any, row: Mapping[str, Any], *, dismissed_transaction_ids: Collection[str], now: datetime
) -> EscalationCheck:
  """The facts an escalation of an open case is decided on. Raises HandoverNotFoundError without the invoice."""
  ledger = await load_ledger_remaining(session, company_id, row["invoice_id"])
  outstanding = None if row["outstanding_principal"] is None else round_ore(row["outstanding_principal"])
  bank_check = await run_bank_check(
    session,
    company_id,
    invoice=ledger.invoice,
    customer_name=ledger.customer_row["name"] if ledger.customer_row else None,
    # A name match counts up to the larger of the two: what the customer may still pay either of us.
    remaining=round_ore(max(ledger.ledger_remaining, outstanding if outstanding is not None else row["claim_amount"])),
    dismissed_transaction_ids=dismissed_transaction_ids,
    today=today_iso_stockholm(now),
    now=now,
  )
  return EscalationCheck(invoice=ledger.invoice, ledger_remaining=ledger.ledger_remaining, provider_outstanding=outstanding, bank_check=bank_check)


def escalation_refusal(
  *,
  ledger_remaining: Decimal,
  provider_outstanding: Decimal | None,
  bank_check: Mapping[str, Any],
  bank_attested: bool,
  channel: Literal["web", "agent"],
) -> CollectionsRefusal | None:
  """Whether an escalation may go ahead: never let the provider escalate an invoice that may already be paid. Refused when the
  books say the invoice is paid, when the books hold a payment the provider has not heard of yet (its outstanding principal is
  above what the books say is owed), when an unbooked bank row may be the payment, and, without a person's attestation in the web
  UI, when the bank is not fresh."""
  if ledger_remaining <= 0:
    return refusal("COLLECTION_NOT_ELIGIBLE", {"blocks": [{"code": "elig_paid"}]})
  if provider_outstanding is not None and ledger_remaining < provider_outstanding:
    return refusal("COLLECTION_PAYMENT_NOT_REPORTED", {"remaining": ledger_remaining, "provider_outstanding": provider_outstanding})
  if bank_check["outcome"] == "candidates":
    return refusal("COLLECTION_BANK_CANDIDATES", {"candidates": [c["transactionId"] for c in bank_check["candidates"] if not c["dismissed"]]})
  if bank_check["outcome"] != "pass" and not (channel == "web" and bank_attested):
    if channel == "web":
      return refusal("COLLECTION_ATTESTATION_REQUIRED", {"attestations": ["bank"]})
    return refusal("COLLECTION_BANK_STALE", {"freshness": bank_check["freshness"]})
  return None


async def hand_over_invoice(deps: Any, params: dict[str, Any]) -> dict[str, Any]:
  """handOverInvoice({invoiceId, startStep, expectedRemaining, attestations, dismissedTransactionIds}): `{ok: True, case,
  registered?}`, `{ok: True, dryRun: True, preview}`, or a CollectionsRefusal `{ok: False, code, status, details?, upstream?}`."""
  raise PortStub("src/lib/collections/case-actions.ts:handOverInvoice")


async def run_case_action(deps: Any, params: dict[str, Any]) -> dict[str, Any]:
  """runCaseAction({invoiceId, action, step, message, until, attestations, dismissedTransactionIds, feeAcknowledged}): as
  hand_over_invoice, without `registered`."""
  raise PortStub("src/lib/collections/case-actions.ts:runCaseAction")
