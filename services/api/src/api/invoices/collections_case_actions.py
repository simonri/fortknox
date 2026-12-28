"""Actions on an open case (port of src/lib/collections/case-actions.ts): pause (optionally until a date), resume, withdraw, dispute,
contest, the decisions the provider waits for, and the start of reminders on a delivered invoice. Shared by POST
/invoices/{id}/collection/actions and the staged operation collections.cases.action. `start` runs only from hand_over_invoice,
after the full handover checklist: those two doors refuse it.

`start` and `approve_step` begin new work: they pass the start gates. They and confirm_not_paid (the provider keeps pursuing the
customer after it) are escalations: before each one the ledger checks, when the dialog opens and again here at commit, that the
invoice is still owed, that the provider has heard of every payment the books hold, and the bank. Every other action serves the
open case and runs whatever the start gates say: a lapsed plan or a kill switch never stops a company from pausing or withdrawing
a case.

Withdrawing after the provider's free days (or when it states none) may cost a fee: the person confirms that before the case is
withdrawn.

`already_paid` is never sent: when the customer has paid, the payment is booked on the invoice and reported to the provider, which
closes the case; when not, confirm_not_paid contests the customer's word.

Idempotency: the key is the case id, the action and how many decisions the company has taken on the case so far. A retry after a
failure sends the same key, so Connect answers it with the first result; the next decision after a success gets a new key.

Answers and rows are mappings with the TypeScript's keys.
"""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import today_iso_stockholm
from api.common.observability.redact import iso_string
from api.common.zod import js_trim
from api.invoices.collections_bank_check import run_bank_check
from api.invoices.collections_case import NewCaseEvent, append_case_events, apply_case_snapshot, count_user_actions, load_open_case_for_invoice
from api.invoices.collections_catalogue import get_collections_provider
from api.invoices.collections_connection import load_live_connection
from api.invoices.collections_eligibility import collection_claim
from api.invoices.collections_errors import CollectionsError
from api.invoices.collections_flags import CollectionsPath
from api.invoices.collections_open_case import handover_refusal, open_collection_case
from api.invoices.collections_readiness import HandoverContext, HandoverNotFoundError, load_company_ore_rounding, load_handover_context, load_handover_invoice
from api.invoices.collections_rows import Row, failure_text, table_of, update_rows
from api.invoices.collections_service_deps import (
  CollectionsRefusal,
  CollectionsServiceDeps,
  adapter_for_connection,
  call_context,
  gate_refusal,
  load_connection_by_id,
  refusal,
  service_log,
)
from api.invoices.collections_stages import (
  BANK_CHECKED_ACTIONS,
  LEDGER_ONLY_CASE_ACTIONS,
  MESSAGE_REQUIRED_ACTIONS,
  MIN_ACTION_MESSAGE,
  pause_until_window,
  withdraw_fee_info,
)
from api.invoices.matchable_statuses import is_owed_invoice_status
from api.logging import Logger
from api.models.platform import CollectionCase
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


def _js_length(value: str) -> int:
  return len(value.encode("utf-16-le", "surrogatepass")) // 2


_ACTION_PATHS: dict[str, CollectionsPath] = {
  "start": "case_start",
  "approve_step": "case_approve_step",
  "pause": "case_pause",
  "resume": "case_resume",
  "withdraw": "case_withdraw",
  "dispute": "case_dispute",
  "contest_dispute": "case_contest_dispute",
  "already_paid": "case_already_paid",
  "confirm_not_paid": "case_confirm_not_paid",
  "approve_legal_action": "case_legal_action_decision",
  "decline_legal_action": "case_legal_action_decision",
}


async def run_case_action(deps: CollectionsServiceDeps, params: Mapping[str, Any]) -> dict[str, Any]:
  """`params`: {invoiceId, action, step? (`start`: where the provider begins), message?, until? (`pause`: the provider postpones its
  next step until and including this date), attestations?: {bank}, dismissedTransactionIds?, feeAcknowledged? (`withdraw`: the
  person saw that the provider may charge), handoverChecked?, dryRun?}. handoverChecked is set only by hand_over_invoice: a
  `start` without it is refused, since the action route and the case action tool cannot carry the handover's facts. Answers {ok:
  True, case}, {ok: True, dryRun: True, preview} or a refusal."""
  now = deps.now() if deps.now else datetime.now(UTC)
  session, company_id = deps.session, deps.company_id
  action: str = params["action"]
  attested = bool((params.get("attestations") or {}).get("bank"))
  dismissed = params.get("dismissedTransactionIds") or []

  row = await load_open_case_for_invoice(session, company_id, params["invoiceId"])
  if row is None or row["submission_status"] != "registered" or not row["provider_case_ref"]:
    return refusal("COLLECTION_CASE_NOT_FOUND")

  refused = gate_refusal(_ACTION_PATHS[action], deps.facts, deps.env)
  if refused:
    return refused
  if action not in row["actions"]:
    return refusal("CONNECTOR_COLLECTIONS_ACTION_UNAVAILABLE", {"action": action, "stage": row["stage"]})
  if action in LEDGER_ONLY_CASE_ACTIONS:
    # The customer says it is paid: book the payment (it is reported to the provider), or contest it.
    return refusal("COLLECTION_REGISTER_PAYMENT", {"invoice_id": row["invoice_id"]})
  if action == "start" and not params.get("handoverChecked"):
    # Starting on a delivered claim is a handover: it runs the handover's checks first (hand_over_invoice).
    return refusal("COLLECTION_START_VIA_HANDOVER", {"invoice_id": row["invoice_id"]})

  message = js_trim(params.get("message") or "") or None
  if action in MESSAGE_REQUIRED_ACTIONS and _js_length(message or "") < MIN_ACTION_MESSAGE:
    return refusal("COLLECTION_ACTION_MESSAGE_REQUIRED", {"min": MIN_ACTION_MESSAGE})
  step = params.get("step") if action == "start" else None
  if action == "start" and not step:
    return refusal("COLLECTION_START_STEP_UNAVAILABLE", {"start_step": None})
  today = today_iso_stockholm(now)
  until: str | None = params.get("until") if action == "pause" else None
  earliest, latest = pause_until_window(today)
  if until is not None and not earliest <= until <= latest:
    return refusal("COLLECTION_PAUSE_UNTIL_INVALID", {"after": today, "latest": latest})
  # Attestations and "not a payment of this invoice" are a person's word, given in the web UI only.
  if deps.channel == "agent" and (attested or dismissed):
    return refusal("COLLECTION_ATTESTATION_WEB_ONLY")

  connection = await load_connection_by_id(session, company_id, row["connection_id"])
  if connection is None:
    return refusal("COLLECTIONS_CONNECTION_NOT_FOUND")

  # Withdrawing after the provider's free days may cost the company a fee: the person confirms it.
  withdraw_fee: dict[str, Any] | None = None
  if action == "withdraw":
    provider = await get_collections_provider(connection["route"])
    withdraw_fee = withdraw_fee_info(row["opened_at"], provider["features"].get("withdrawFreeDays") if provider else None, now)
    if withdraw_fee["mayApply"] and not params.get("feeAcknowledged"):
      details = {"free_days": withdraw_fee["freeDays"], "free_until": withdraw_fee["freeUntil"]}
      return refusal("COLLECTION_WITHDRAW_FEE_UNACKNOWLEDGED", details)

  # Before the provider may keep pursuing the customer: is the invoice still owed, and unpaid in the bank?
  bank_checked_at: str | None = None
  if action in BANK_CHECKED_ACTIONS:
    try:
      check = await load_escalation_check(session, company_id, row, dismissed_transaction_ids=dismissed, now=now)
    except HandoverNotFoundError:
      return refusal("INVOICE_NOT_FOUND")
    escalation = escalation_refusal(
      ledger_remaining=check.ledger_remaining,
      provider_outstanding=check.provider_outstanding,
      bank_check=check.bank_check,
      bank_attested=attested,
      channel=deps.channel,
    )
    if escalation:
      return escalation
    bank_checked_at = check.bank_check["checkedAt"]

  if params.get("dryRun"):
    preview = {
      "invoice_id": row["invoice_id"],
      "case_id": row["id"],
      "case_number": row["provider_case_number"],
      "stage": row["stage"],
      "action": action,
      "until": until,
      "bank_checked": bank_checked_at is not None,
      "withdraw_fee_may_apply": withdraw_fee["mayApply"] if withdraw_fee else None,
    }
    return {"ok": True, "dryRun": True, "preview": preview}

  adapter = adapter_for_connection(deps.adapter_for, connection)
  request = {
    "idempotencyKey": f"{row['id']}:{action}:{await count_user_actions(session, row['id'])}",
    "caseRef": row["provider_case_ref"],
    "action": action,
    "step": step,
    "message": message,
    "until": until,
  }
  log = service_log(deps.log, "collections/case-actions")
  try:
    snapshot = await adapter.case_action(call_context(company_id, connection), request)
  except CollectionsError as error:
    log.warning("collection case action failed", caseId=row["id"], action=action, code=error.code)
    return {"ok": False, "code": error.code, "status": 503 if error.retryable else 409, "upstream": error}

  case = (await apply_case_snapshot(session, row, snapshot, now=now, user_id=deps.actor.user_id)).row
  if action == "resume" and case["paused_by_sweep"]:
    # A person resumed the case: the automatic pause (the bank sweep, the reconciliation) is over.
    case = await _patch_case(session, case, {"paused_by_sweep": False, "pause_reason": None}, log)
  if bank_checked_at:
    await _patch_case(session, case, {"last_bank_checked_at": bank_checked_at}, log)
  raw = {
    "action": action,
    "step": step,
    "until": until,
    "has_message": message is not None,
    "channel": deps.channel,
    **({"bank_checked_at": bank_checked_at, "bank_attested": attested} if bank_checked_at else {}),
    **({"dismissed_transaction_ids": dismissed} if dismissed else {}),
    **({"withdraw_fee_may_apply": withdraw_fee["mayApply"], "withdraw_fee_acknowledged": bool(params.get("feeAcknowledged"))} if withdraw_fee else {}),
  }
  decision: NewCaseEvent = {
    "kind": "user_action",
    "label": action,
    "occurredAt": iso_string(now),
    "actorUserId": deps.actor.user_id,
    "direction": "internal",
    "raw": raw,
  }
  await append_case_events(session, case, [decision])
  return {"ok": True, "case": {**case, "last_bank_checked_at": bank_checked_at or case["last_bank_checked_at"]}}


async def _patch_case(session: AsyncSession, case: Row, patch: dict[str, Any], log: Logger) -> Row:
  """The provider has already acted: a failed bookkeeping column is logged, never the action's failure."""
  try:
    async with session.begin_nested():
      await update_rows(session, CollectionCase, patch, table_of(CollectionCase).c.id == case["id"])
  except Exception as error:
    log.warning("collection_cases update failed", caseId=case["id"], columns=list(patch), error=failure_text(error))
    return case
  return {**case, **patch}


async def hand_over_invoice(deps: CollectionsServiceDeps, params: Mapping[str, Any]) -> dict[str, Any]:
  """ "Skicka till inkasso" from the invoice: a new handover (open_collection_case, whose `params` these are), or, for an invoice the
  provider only delivered and watches, the start of reminders on that same claim."""
  open_case = await load_open_case_for_invoice(deps.session, deps.company_id, params["invoiceId"])
  if open_case is None or open_case["stage"] != "invoice_sent" or open_case["submission_status"] != "registered":
    return await open_collection_case(deps, params)

  # The same checks as a new handover, except that the case exists.
  refused = gate_refusal("case_start", deps.facts, deps.env)
  if refused:
    return refused
  connection = await load_live_connection(deps.session, deps.company_id)
  if connection is None:
    return refusal("COLLECTIONS_NOT_ACTIVE")
  provider = await get_collections_provider(connection["route"])
  dismissed = params.get("dismissedTransactionIds") or []
  try:
    ctx = await load_handover_context(
      deps.session,
      deps.company_id,
      params["invoiceId"],
      connection=connection,
      features=provider["features"] if provider else None,
      dismissed_transaction_ids=dismissed,
      purpose="collections_check",
      user_id=deps.actor.user_id,
      now=deps.now() if deps.now else datetime.now(UTC),
      log=deps.log,
    )
  except HandoverNotFoundError:
    return refusal("INVOICE_NOT_FOUND")
  blocks = [b for b in ctx["eligibility"]["blocks"] if b["code"] != "elig_open_case"]
  checked: HandoverContext = {**ctx, "eligibility": {**ctx["eligibility"], "blocks": blocks, "eligible": not blocks}}
  problem = handover_refusal(checked, params, deps.channel)
  if problem:
    return problem
  step = params.get("startStep") or "reminder"
  if params.get("dryRun"):
    return {"ok": True, "dryRun": True, "preview": {"invoice_id": params["invoiceId"], "case_id": open_case["id"], "action": "start", "start_step": step}}
  return await run_case_action(
    deps,
    {
      "invoiceId": params["invoiceId"],
      "action": "start",
      "step": step,
      "attestations": {"bank": (params.get("attestations") or {}).get("bank")},
      "dismissedTransactionIds": dismissed,
      "handoverChecked": True,
    },
  )
