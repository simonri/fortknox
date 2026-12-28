"""src/lib/invoices/duplicate-guard-history.ts: behandlingshistorik for a deliberately bypassed payment guard.

The duplicate-payment guard warns before a payment is booked and the caller can override it (dashboard dialog and v1
`force: true`, MCP `allow_duplicate`). BFNAR 2013:2 p. 9.16 wants the processing history to show that the user was
warned and booked anyway, and behandlingshistorik is reported out of `audit_log`, so the record goes there. One
record on both sides of the ledger, on every door: the settlement writes it, not the door.

The detector is re-run on the bypass path (it is skipped when force is set) so the record can NAME the bank row or
voucher that was bypassed. An empty result is still recorded: "the guard found nothing at that moment" is itself the
fact an auditor needs.

Nothing here may break a payment that is already posted: the detector and the insert each run in a savepoint, every
failure is logged and swallowed, and the function never raises.
"""

import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal, NotRequired, TypedDict

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices import duplicate_payment_candidates
from api.money import round_ore, to_double

log = structlog.get_logger("invoices/duplicate-guard-history")

# audit_log.action for "a guard warned, the user booked anyway" (migration 20260914150102).
GUARD_BYPASSED_ACTION: Final = "GUARD_BYPASSED"

# new_state.guard discriminator: the behandlingshistorik renderer maps it to the Swedish event label, a stable contract.
SUPPLIER_INVOICE_DUPLICATE_PAYMENT_GUARD: Final = "supplier_invoice_duplicate_payment"
INVOICE_DUPLICATE_PAYMENT_GUARD: Final = "invoice_duplicate_payment"


class DuplicateGuardBypassActor(TypedDict):
  """Who overrode the guard, in the vocabulary of the audit_log actor columns."""

  user_id: str | None
  actor_id: NotRequired[str | None]
  actor_type: NotRequired[Literal["user", "api_key", "mcp_oauth", "cron", "system", "agent_chat"]]
  actor_label: NotRequired[str | None]


def _json_number(value: Any) -> Any:
  return None if value is None else to_double(value)


@dataclass(frozen=True, slots=True)
class _Side:
  guard: str
  table_name: Literal["invoices", "supplier_invoices"]
  number_field: Literal["invoice_number", "supplier_invoice_number"]
  id_field: Literal["invoice_id", "supplier_invoice_id"]
  label: str


_SUPPLIER_SIDE = _Side(SUPPLIER_INVOICE_DUPLICATE_PAYMENT_GUARD, "supplier_invoices", "supplier_invoice_number", "supplier_invoice_id", "supplier invoice")
_CUSTOMER_SIDE = _Side(INVOICE_DUPLICATE_PAYMENT_GUARD, "invoices", "invoice_number", "invoice_id", "invoice")


async def _record_guard_bypass(
  session: AsyncSession,
  side: _Side,
  detect: Callable[[], Awaitable[Sequence[Mapping[str, Any]]]],
  *,
  company_id: Any,
  invoice: Mapping[str, Any],
  payment_amount: Any,
  payment_date: str,
  journal_entry_id: Any,
  actor: Mapping[str, Any],
  payment_account: str | None,
) -> None:
  """Re-run the detector and append the audit row. An unevaluated candidate set is not a clean "no duplicate": the
  override is recorded anyway and says the check could not be re-run."""
  invoice_id = str(invoice["id"])
  number = invoice.get(side.number_field)
  log_context = {"companyId": str(company_id), side.id_field: invoice_id}
  candidates: Sequence[Mapping[str, Any]] = []
  detector_failed = False
  try:
    async with session.begin_nested():
      candidates = await detect()
  except Exception as err:
    detector_failed = True
    log.warning("duplicate-guard bypass: detector re-run failed, recording without candidates", error=str(err), **log_context)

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

  found = "detector could not be re-run" if detector_failed else f"{len(recorded)} candidate transaction(s) at booking time"
  description = f"Duplicate-payment guard bypassed with force on {side.label} {invoice_id if number is None else number}: {found}"
  new_state = {
    "guard": side.guard,
    "reason": "force",
    side.id_field: invoice_id,
    side.number_field: number,
    "payment_amount": to_double(round_ore(payment_amount)),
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
          VALUES (:user_id, :company_id, :action, :table_name, :record_id, :actor_id, :actor_type, :actor_label, NULL,
                  CAST(:new_state AS jsonb), :description)
        """),
        {
          "user_id": actor.get("user_id"),
          "company_id": str(company_id),
          "action": GUARD_BYPASSED_ACTION,
          "table_name": side.table_name,
          "record_id": invoice_id,
          "actor_id": actor.get("actor_id"),
          "actor_type": actor["actor_type"] if actor.get("actor_type") is not None else "user",
          "actor_label": actor.get("actor_label"),
          "new_state": json.dumps(new_state),
          "description": description,
        },
      )
  except Exception as err:
    # error, not warning: a dropped row here is a statutory gap (the override happened and left no durable trace).
    log.exception("audit_log insert failed for duplicate-guard bypass", journalEntryId=str(journal_entry_id), error=str(err), **log_context)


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
  `payment_account` is None when the caller named none or supplied custom lines: the voucher named by `journal_entry_id`
  is the authority on what was credited."""
  await _record_guard_bypass(
    session,
    _SUPPLIER_SIDE,
    lambda: duplicate_payment_candidates.find_duplicate_payment_candidates_for_supplier_invoice(
      session,
      company_id=company_id,
      invoice={
        key: invoice.get(key) for key in ("supplier_invoice_number", "payment_reference", "supplier_name", "currency", "total", "total_sek", "exchange_rate")
      },
      payment_amount=payment_amount,
      payment_date=payment_date,
    ),
    company_id=company_id,
    invoice=invoice,
    payment_amount=payment_amount,
    payment_date=payment_date,
    journal_entry_id=journal_entry_id,
    actor=actor,
    payment_account=payment_account,
  )


async def record_invoice_duplicate_guard_bypass(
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
  """The customer side's record: record_supplier_invoice_duplicate_guard_bypass's twin. `invoice` carries id,
  invoice_number, customer_name, currency, total, total_sek and exchange_rate."""
  await _record_guard_bypass(
    session,
    _CUSTOMER_SIDE,
    lambda: duplicate_payment_candidates.find_duplicate_payment_candidates_for_invoice(
      session,
      company_id=company_id,
      invoice={key: invoice.get(key) for key in ("invoice_number", "customer_name", "currency", "total", "total_sek", "exchange_rate")},
      payment_amount=payment_amount,
      payment_date=payment_date,
    ),
    company_id=company_id,
    invoice=invoice,
    payment_amount=payment_amount,
    payment_date=payment_date,
    journal_entry_id=journal_entry_id,
    actor=actor,
    payment_account=payment_account,
  )
