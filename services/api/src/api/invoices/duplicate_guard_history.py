"""src/lib/invoices/duplicate-guard-history.ts: behandlingshistorik for a deliberately bypassed payment guard.

The duplicate-payment guard warns before a supplier payment is booked and the caller can override it with
`force: true` (dashboard dialog, v1 API). BFNAR 2013:2 p. 9.16 wants the processing history to show that the user was
warned and booked anyway, and behandlingshistorik is reported out of `audit_log`, so the record goes there.

The detector is re-run on the bypass path (it is skipped when force is set) so the record can NAME the bank row or
voucher that was bypassed. An empty result is still recorded: "the guard found nothing at that moment" is itself the
fact an auditor needs.

Nothing here may break a payment that is already posted: the detector and the insert each run in a savepoint, every
failure is logged and swallowed, and the function never raises.
"""

import json
from collections.abc import Mapping
from typing import Any, Final, Literal, NotRequired, TypedDict

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices import duplicate_payment_candidates
from api.money import js_round2, to_double

log = structlog.get_logger("invoices/duplicate-guard-history")

# audit_log.action for "a guard warned, the user booked anyway" (migration 20260914150102).
GUARD_BYPASSED_ACTION: Final = "GUARD_BYPASSED"

# new_state.guard discriminator: the behandlingshistorik renderer maps it to the Swedish event label, a stable contract.
SUPPLIER_INVOICE_DUPLICATE_PAYMENT_GUARD: Final = "supplier_invoice_duplicate_payment"


class DuplicateGuardBypassActor(TypedDict):
  """Who overrode the guard, in the vocabulary of the audit_log actor columns."""

  user_id: str | None
  actor_id: NotRequired[str | None]
  actor_type: NotRequired[Literal["user", "api_key", "mcp_oauth", "cron", "system", "agent_chat"]]
  actor_label: NotRequired[str | None]


def _json_number(value: Any) -> Any:
  return None if value is None else to_double(value)


async def record_supplier_invoice_duplicate_guard_bypass(
  session: AsyncSession,
  *,
  company_id: Any,
  invoice: Mapping[str, Any],
  payment_amount: Any,
  payment_date: str,
  journal_entry_id: Any,
  actor: Mapping[str, Any],
  payment_account: str | None = None,
) -> None:
  """Record that the supplier-invoice duplicate-payment guard was bypassed with force, with what it would have flagged
  at that moment. `invoice` carries id plus the detector's own fields (supplier_invoice_number, payment_reference,
  supplier_name, currency, total, total_sek, exchange_rate), so a payment banded in one currency is re-detected in it.
  `payment_account` is None when the caller let the generator default or supplied custom lines: the voucher named by
  `journal_entry_id` is the authority on what was credited."""
  invoice_id = invoice["id"]
  candidates: list[Mapping[str, Any]] = []
  detector_failed = False
  try:
    async with session.begin_nested():
      candidates = await duplicate_payment_candidates.find_duplicate_payment_candidates_for_supplier_invoice(
        session,
        company_id=company_id,
        invoice={
          "supplier_invoice_number": invoice.get("supplier_invoice_number"),
          "payment_reference": invoice.get("payment_reference"),
          "supplier_name": invoice.get("supplier_name"),
          "currency": invoice.get("currency"),
          "total": invoice.get("total"),
          "total_sek": invoice.get("total_sek"),
          "exchange_rate": invoice.get("exchange_rate"),
        },
        payment_amount=payment_amount,
        payment_date=payment_date,
      )
  except Exception as err:
    # An unevaluated candidate set is not a clean "no duplicate": record the override anyway and say so.
    detector_failed = True
    log.warning(
      "duplicate-guard bypass: detector re-run failed, recording without candidates",
      companyId=str(company_id),
      supplierInvoiceId=str(invoice_id),
      error=str(err),
    )

  recorded = [
    {
      "transaction_id": candidate["id"],
      "date": candidate["date"],
      "amount": _json_number(candidate["amount"]),
      "match_reason": candidate["match_reason"],
      "match_confidence": candidate["match_confidence"],
      "journal_entry_id": candidate.get("journal_entry_id"),
    }
    for candidate in candidates
  ]

  label = invoice_id if invoice.get("supplier_invoice_number") is None else invoice["supplier_invoice_number"]
  description = (
    f"Duplicate-payment guard bypassed with force on supplier invoice {label}: detector could not be re-run"
    if detector_failed
    else f"Duplicate-payment guard bypassed with force on supplier invoice {label}: {len(recorded)} candidate transaction(s) at booking time"
  )
  new_state = {
    "guard": SUPPLIER_INVOICE_DUPLICATE_PAYMENT_GUARD,
    "reason": "force",
    "supplier_invoice_id": str(invoice_id),
    "supplier_invoice_number": invoice.get("supplier_invoice_number"),
    "payment_amount": to_double(js_round2(payment_amount)),
    "payment_currency": invoice["currency"] if invoice.get("currency") is not None else "SEK",
    "payment_date": payment_date,
    "payment_account": payment_account,
    "journal_entry_id": str(journal_entry_id),
    "detector_failed": detector_failed,
    "candidate_count": len(recorded),
    "candidates": recorded,
  }

  try:
    async with session.begin_nested():
      await session.execute(
        text("""
          INSERT INTO audit_log
            (user_id, company_id, action, table_name, record_id, actor_id, actor_type, actor_label, old_state, new_state, description)
          VALUES (:user_id, :company_id, :action, 'supplier_invoices', :record_id, :actor_id, :actor_type, :actor_label, NULL,
                  CAST(:new_state AS jsonb), :description)
        """),
        {
          "user_id": actor.get("user_id"),
          "company_id": str(company_id),
          "action": GUARD_BYPASSED_ACTION,
          "record_id": str(invoice_id),
          "actor_id": actor.get("actor_id"),
          "actor_type": actor["actor_type"] if actor.get("actor_type") is not None else "user",
          "actor_label": actor.get("actor_label"),
          "new_state": json.dumps(new_state),
          "description": description,
        },
      )
  except Exception as err:
    # error, not warning: a dropped row here is a statutory gap (the override happened and left no durable trace).
    log.exception(
      "audit_log insert failed for duplicate-guard bypass",
      companyId=str(company_id),
      supplierInvoiceId=str(invoice_id),
      journalEntryId=str(journal_entry_id),
      error=str(err),
    )
