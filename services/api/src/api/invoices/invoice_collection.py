"""What the invoice page shows about collections for one invoice (port of src/lib/collections/invoice-collection.ts,
invoicing.api.18): the case (open, or the latest closed or refused one) with its trail, and, when a dialog asks, whether and how the
invoice can be handed over, or whether an open case may be escalated.

Reading the case is an obligation path: it runs whatever the start gates say. Opening the page refreshes an open case from the
provider at most once a minute. Answers are mappings with the TypeScript's keys; the web's types are in
apps/web/src/lib/collections/invoice-collection.ts.
"""

from collections.abc import Awaitable, Callable, Collection, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices.collection_forwarding import NO_CASE_FORWARDS, load_case_forward_state, load_forward_issues
from api.invoices.collections_bank_sweep import load_possible_payments
from api.invoices.collections_case import (
  apply_case_snapshot,
  case_view,
  load_case_events,
  load_current_case_for_invoice,
  load_open_case_for_invoice,
  record_case_sync_error,
)
from api.invoices.collections_case_actions import escalation_refusal, load_escalation_check
from api.invoices.collections_catalogue import get_collections_provider
from api.invoices.collections_connection import load_live_connection
from api.invoices.collections_eligibility import missing_address_fields
from api.invoices.collections_errors import CollectionsError
from api.invoices.collections_open_case import retry_submitted_case
from api.invoices.collections_readiness import HandoverContext, load_handover_context
from api.invoices.collections_rows import Row, failure_text
from api.invoices.collections_service_deps import AdapterFor, adapter_for_connection, call_context, load_connection_by_id, service_log
from api.invoices.collections_stages import BANK_CHECKED_ACTIONS
from api.invoices.collections_start_step import resolve_start_step, start_steps_for
from api.logging import Logger

CASE_REFRESH_THROTTLE = timedelta(minutes=1)
"""An open case is re-read from the provider when the page opens, at most this often."""
SUBMISSION_RETRY_THROTTLE = timedelta(seconds=30)
"""A submitted case is retried from the page at most this often (the cron also retries)."""

_LOG_SCOPE = "collections/invoice-collection"


async def refresh_case(
  session: AsyncSession, row: Row, *, now: datetime | None = None, adapter_for: AdapterFor | None = None, log: Logger | None = None
) -> Row:
  """Read an open, registered case from the provider and store what it says; a failure is recorded on the case."""
  if not row["is_open"] or row["submission_status"] != "registered" or not row["provider_case_ref"]:
    return row
  connection = await load_connection_by_id(session, row["company_id"], row["connection_id"])
  if connection is None:
    return row
  try:
    adapter = adapter_for_connection(adapter_for, connection)
    snapshot = await adapter.get_case(call_context(row["company_id"], connection), {"caseRef": row["provider_case_ref"]})
    return (await apply_case_snapshot(session, row, snapshot, now=now)).row
  except CollectionsError as error:
    service_log(log, _LOG_SCOPE).warning("collection case refresh failed", caseId=row["id"], code=error.code)
    await record_case_sync_error(session, row, error.code)
    return {**row, "sync_error": error.code}


def _stale(at: str | None, now: datetime, throttle: timedelta) -> bool:
  return not at or now - datetime.fromisoformat(at) >= throttle


async def load_invoice_case(
  session: AsyncSession,
  company_id: Any,
  invoice_id: str,
  *,
  refresh: bool,
  now: datetime | None = None,
  adapter_for: AdapterFor | None = None,
  log: Logger | None = None,
) -> dict[str, Any] | None:
  """The invoice's case for the page, refreshed when it is due. None when the invoice never had one."""
  now = now or datetime.now(UTC)
  log = service_log(log, _LOG_SCOPE)
  row = await load_current_case_for_invoice(session, company_id, invoice_id)
  if row is None:
    return None
  case_id = row["id"]

  async def or_else[T](load: Callable[[], Awaitable[T]], fallback: T, failure: str) -> T:
    """The card still renders when one of its parts cannot be read."""
    try:
      async with session.begin_nested():
        return await load()
    except Exception as error:
      log.warning(failure, caseId=case_id, error=failure_text(error))
      return fallback

  # A payment or credit note the provider took in after the stored snapshot makes its amounts out of date: read the case again at
  # once, whatever the throttle says (unless the last read failed: then the throttle stands). One still on its way tells the page
  # to read again shortly.
  forwards, synced_at = NO_CASE_FORWARDS, row["last_synced_at"]
  if row["submission_status"] == "registered":
    forwards = await or_else(
      lambda: load_case_forward_state(session, company_id, case_id, synced_at, now), NO_CASE_FORWARDS, "collection case forwards not loaded"
    )
  if refresh and row["is_open"]:
    if row["submission_status"] == "registered":
      if (forwards.reported_since and row["sync_error"] is None) or _stale(synced_at, now, CASE_REFRESH_THROTTLE):
        row = await refresh_case(session, row, now=now, adapter_for=adapter_for, log=log)
    elif row["submission_status"] == "submitted" and _stale(row["updated_at"], now, SUBMISSION_RETRY_THROTTLE):
      # Not in a savepoint: the retry commits the submitted case before it calls the provider.
      try:
        retried = await retry_submitted_case(session, case_id, now=now, adapter_for=adapter_for, log=log)
        row = retried.case if retried else row
      except Exception as error:
        log.warning("collection case retry from the page failed", caseId=case_id, error=failure_text(error))

  events = await load_case_events(session, case_id)
  # Att göra keeps counting the forwards the card could not read.
  issues = await or_else(lambda: load_forward_issues(session, company_id, invoice_id), [], "collection forward issues not loaded")
  possible_payments: list[dict[str, Any]] = []
  if row["is_open"]:
    possible_payments = await or_else(lambda: load_possible_payments(session, company_id, case_id), [], "collection possible payments not loaded")
  return case_view(row, events, issues, possible_payments, forwards_in_flight=row["is_open"] and forwards.in_flight)


def bank_check_view(result: Mapping[str, Any]) -> dict[str, Any]:
  """The bank check as the dialogs show it."""
  return {
    "outcome": result["outcome"],
    "freshness": result["freshness"],
    "lastSyncedAt": result["lastSyncedAt"],
    "accounts": [
      {
        "name": a["name"],
        "ledgerAccount": a["ledgerAccount"],
        "syncedAt": a["syncedAt"],
        "fresh": a["fresh"],
        "connected": a["bankConnectionId"] is not None,
      }
      for a in result["payeeAccounts"]
    ],
    "candidates": result["candidates"],
  }


_IDENTITY = {"valid": "ok", "invalid": "invalid", "none": "missing"}


def readiness_view(ctx: HandoverContext, connection: Mapping[str, Any], features: Mapping[str, Any] | None) -> dict[str, Any]:
  """The dialog's checklist, claim and choices (CollectionReadinessView)."""
  eligibility, customer, invoice, open_case = ctx["eligibility"], ctx["customer"], ctx["invoice"], ctx["openCase"]
  # The invoice was delivered through the provider and is watched: the dialog starts reminders on that claim.
  watching = open_case is not None and open_case["stage"] == "invoice_sent" and open_case["submission_status"] == "registered"
  blocks = [b for b in eligibility["blocks"] if not (watching and b["code"] == "elig_open_case")]
  identity = "not_needed"
  if eligibility["debtorKind"] == "private":
    identity = _IDENTITY[customer["personalNumber"]["status"]] if customer else "missing"
  features = features or {}
  offered = features.get("startSteps")
  start_steps = start_steps_for(["reminder", "collection"] if offered is None else offered, eligibility["reminderFeeAgreed"])
  default_start_step = connection["default_start_step"]
  return {
    "eligible": not blocks,
    "blocks": blocks,
    "hints": eligibility["hints"],
    "invoiceNumber": invoice["invoice_number"],
    "dueDate": invoice["due_date"],
    "overdueDays": eligibility["overdueDays"],
    "claim": eligibility["claim"],
    # A ROT/RUT invoice: the claim is the customer's share only.
    "rotRut": (invoice["deduction_total"] or 0) > 0,
    "customer": {
      "id": customer["id"] if customer else None,
      "name": customer["name"] if customer else None,
      "kind": eligibility["debtorKind"],
      "missingAddress": missing_address_fields(customer) if customer else [],
      # private: whether a valid personnummer will be sent.
      "identity": identity,
    },
    "deliveryAttestation": eligibility["deliveryAttestation"],
    "responseAttestation": eligibility["responseAttestation"],
    "reminderFee": {"agreed": eligibility["reminderFeeAgreed"], "since": eligibility["reminderFeeSince"]},
    "bankCheck": bank_check_view(ctx["bankCheck"]),
    "startSteps": start_steps,
    "defaultStartStep": resolve_start_step(default_start_step, start_steps) or default_start_step,
    "minimumAmount": connection["minimum_amount"],
    "watching": watching,
    # Days after handover within which a withdrawal is free; None = unknown (the withdraw dialog always warns).
    "withdrawFreeDays": features.get("withdrawFreeDays"),
  }


async def load_invoice_readiness(
  session: AsyncSession,
  company_id: Any,
  invoice_id: str,
  dismissed_transaction_ids: Collection[str] = (),
  *,
  user_id: Any,
  now: datetime | None = None,
  log: Logger | None = None,
) -> dict[str, Any] | None:
  """The dialog's readiness for one invoice; None when the company has no live connection."""
  connection = await load_live_connection(session, company_id)
  if connection is None:
    return None
  provider = await get_collections_provider(connection["route"])
  features = provider["features"] if provider else None
  ctx = await load_handover_context(
    session,
    company_id,
    invoice_id,
    connection=connection,
    features=features,
    dismissed_transaction_ids=dismissed_transaction_ids,
    purpose="collections_check",
    user_id=str(user_id),
    now=now,
    log=log,
  )
  return readiness_view(ctx, connection, features)


async def load_case_escalation_check(
  session: AsyncSession,
  company_id: Any,
  invoice_id: str,
  dismissed_transaction_ids: Collection[str] = (),
  *,
  now: datetime | None = None,
  log: Logger | None = None,
) -> dict[str, Any] | None:
  """The click-time check before an escalation of an open case (approve_step, confirm_not_paid, start on a watched claim): what the
  books say is owed, what the provider last said, the bank check, and the refusal the commit would answer now without an
  attestation (None = it may go ahead). The commit runs the same check again (collections_case_actions)."""
  row = await load_open_case_for_invoice(session, company_id, invoice_id)
  if row is None or row["submission_status"] != "registered" or BANK_CHECKED_ACTIONS.isdisjoint(row["actions"]):
    return None
  check = await load_escalation_check(session, company_id, row, dismissed_transaction_ids=dismissed_transaction_ids, now=now or datetime.now(UTC))
  refused = escalation_refusal(
    ledger_remaining=check.ledger_remaining,
    provider_outstanding=check.provider_outstanding,
    bank_check=check.bank_check,
    bank_attested=False,
    channel="web",
  )
  return {
    "remaining": check.ledger_remaining,
    "providerOutstanding": check.provider_outstanding,
    "refusal": {k: refused[k] for k in ("code", "details") if refused.get(k)} if refused else None,
    "bankCheck": bank_check_view(check.bank_check),
  }
