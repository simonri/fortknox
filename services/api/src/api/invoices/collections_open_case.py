"""Port of src/lib/collections/open-case.ts (early, for invoicing.api.16): hand one invoice over to the company's collections
provider. Shared by POST /invoices/{id}/collection, the staged operation collections.cases.open, the daily batch and the sync
cron's retry.

Order (never hand over an invoice that may already be paid):
  1. Start gates (collections_flags): kill switch, pilot, capability, activation.
  2. The facts again (collections_readiness): eligibility and the bank check run at commit too, not only when the dialog opened.
  3. Attestations: only a person in the web UI gives them; an agent's handover needs a delivered invoice, no customer response and
     a bank check that passed.
  4. The amount still owed must equal what the person saw.
  5. The case row is reserved (preparing), the request built (the personnummer revealed and logged, the PDF archived), the row
     marked submitted with the request minus the personnummer and the PDF bytes and committed, and only then is Connect called
     with the row id as idempotency key.
  6. Registered: the snapshot is stored. Refused: the case is closed as failed. A timeout or another retryable failure leaves it
     submitted, and the sync cron repeats the exact same request.

Inputs and answers are mappings with the TypeScript's keys: {invoiceId, startStep?, expectedRemaining, attestations?: {bank,
delivery, imported, response}, dismissedTransactionIds?, origin?, caseId? (the daily batch's deterministic id), pendingOperationId?,
dryRun?} in; {ok: True, case, registered}, {ok: True, dryRun: True, preview} or a CollectionsRefusal out.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal, cast

import structlog
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.common.dates import today_iso_stockholm
from api.common.invariants.org_number import normalize_org_number
from api.common.js_error import js_slice
from api.common.js_json import to_js_value
from api.common.observability.redact import iso_string
from api.common.zod import js_trim
from api.events.bus import event_bus
from api.events.types import CollectionCaseOpened, event
from api.invoices.collection_forwarding import seed_forwards_at_registration
from api.invoices.collections_bank_check import bank_check_snapshot
from api.invoices.collections_case import append_case_events, apply_case_snapshot, load_case_by_id
from api.invoices.collections_case_document import HandoverDocument, HandoverDocumentError, read_archived_document, resolve_handover_document
from api.invoices.collections_catalogue import get_collections_provider
from api.invoices.collections_connection import load_live_connection
from api.invoices.collections_eligibility import Eligibility, debtor_country_code
from api.invoices.collections_errors import CONNECTOR_PROTOCOL_ERROR, CollectionsError
from api.invoices.collections_readiness import HandoverContext, HandoverNotFoundError, load_handover_context, reveal_debtor_personal_number
from api.invoices.collections_rows import Row, insert_row, read_row, table_of, update_rows
from api.invoices.collections_service_deps import (
  AdapterFor,
  CollectionsRefusal,
  CollectionsServiceDeps,
  adapter_for_connection,
  call_context,
  gate_refusal,
  land,
  load_connection_by_id,
  refusal,
  service_log,
)
from api.invoices.collections_start_step import CollectionsStartStep, resolve_start_step, start_step_refusal_code, start_steps_for
from api.logging import Logger
from api.models.platform import CollectionCase
from api.money import round_ore

type Channel = Literal["web", "agent"]

_default_log = structlog.get_logger("collections/open-case")
_CASES = table_of(CollectionCase)


def _attestation_problems(ctx: HandoverContext, input_: Mapping[str, Any], channel: Channel) -> tuple[list[str], bool]:
  """The attestations the facts call for and nobody gave, and whether an agent gave one."""
  given = input_.get("attestations") or {}
  # A dismissed bank row ("not a payment of this invoice") is a person's word too.
  if channel == "agent" and (any(given.get(k) for k in ("bank", "delivery", "imported", "response")) or input_.get("dismissedTransactionIds")):
    return [], True
  eligibility = ctx["eligibility"]
  missing = []
  if eligibility["deliveryAttestation"] == "imported" and not given.get("imported"):
    missing.append("imported")
  if eligibility["deliveryAttestation"] == "not_delivered" and not given.get("delivery"):
    missing.append("delivery")
  if eligibility["responseAttestation"] and not given.get("response"):
    missing.append("response")
  if ctx["bankCheck"]["outcome"] in ("stale", "no_bank") and not given.get("bank"):
    missing.append("bank")
  return missing, False


def handover_refusal(ctx: HandoverContext, input_: Mapping[str, Any], channel: Channel) -> CollectionsRefusal | None:
  """The checks that refuse a handover, in the order a person fixes them; None when it may go ahead."""
  eligibility, bank_check = ctx["eligibility"], ctx["bankCheck"]
  if not eligibility["eligible"]:
    return refusal("COLLECTION_NOT_ELIGIBLE", {"blocks": eligibility["blocks"]})
  if bank_check["outcome"] == "candidates":
    return refusal("COLLECTION_BANK_CANDIDATES", {"candidates": [c["transactionId"] for c in bank_check["candidates"] if not c["dismissed"]]})
  missing, agent_refused = _attestation_problems(ctx, input_, channel)
  if agent_refused:
    return refusal("COLLECTION_ATTESTATION_WEB_ONLY")
  if missing:
    if channel == "agent":
      if "bank" in missing:
        return refusal("COLLECTION_BANK_STALE", {"freshness": bank_check["freshness"]})
      return refusal("COLLECTION_ATTESTATION_WEB_ONLY", {"attestations": missing})
    return refusal("COLLECTION_ATTESTATION_REQUIRED", {"attestations": missing})
  remaining = eligibility["claim"]["remaining"]
  if round_ore(input_["expectedRemaining"]) != remaining:
    return refusal("COLLECTION_REMAINING_CHANGED", {"remaining": remaining})
  return None


def prior_payments_for(invoice: Mapping[str, Any], payments: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]] | None:
  """The payments the provider is told about: every recorded payment row, plus the part of paid_amount no row explains (an invoice
  paid in part in the previous system), so the provider's remaining equals ours. None when the history cannot be told."""
  rows = [p for p in payments if round_ore(p["amount"]) != 0]
  if any(p["amount"] < 0 for p in rows):
    return None
  prior = [{"paymentRef": p["id"], "date": p["payment_date"], "amount": round_ore(p["amount"])} for p in sorted(rows, key=lambda p: p["payment_date"])]
  gap = round_ore((invoice["paid_amount"] or 0) - sum((p["amount"] for p in prior), Decimal(0)))
  if gap < 0:
    return None
  if gap > 0:
    paid_on = invoice["paid_at"][:10] if invoice["paid_at"] else invoice["invoice_date"]
    prior.append({"paymentRef": f"{invoice['id']}:prior", "date": paid_on, "amount": gap})
  return prior


_EMAIL = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")


def _trimmed(value: str | None, longest: int) -> str | None:
  return js_slice(js_trim(value or ""), longest) or None


def _debtor_for(customer: Mapping[str, Any], eligibility: Eligibility, personal_number: str | None) -> dict[str, Any]:
  email = js_trim(customer["email"] or "")
  return {
    "kind": eligibility["debtorKind"],
    "name": js_slice(js_trim(customer["name"]), 200),
    "orgNumber": normalize_org_number(customer["org_number"]) if eligibility["debtorKind"] == "business" else None,
    "personalNumber": personal_number,
    "vatNumber": _trimmed(customer["vat_number"], 20),
    "customerNumber": _trimmed(customer["customer_number"], 50),
    "accountingDebtorRef": customer["id"],
    "email": js_slice(email, 254) if _EMAIL.fullmatch(email) else None,
    "phone": _trimmed(customer["phone"], 30),
    "address": {
      "line1": js_slice(js_trim(customer["address_line1"]), 100),
      "line2": _trimmed(customer["address_line2"], 100),
      "postalCode": js_slice(js_trim(customer["postal_code"]), 12),
      "city": js_slice(js_trim(customer["city"]), 60),
      "countryCode": debtor_country_code(customer["country"] if customer["country"] is not None else "SE"),
    },
  }


def build_open_case_request(
  *,
  case_id: str,
  ctx: HandoverContext,
  start_step: CollectionsStartStep,
  prior_payments: list[dict[str, Any]],
  personal_number: str | None,
  document: HandoverDocument,
) -> dict[str, Any]:
  """The open-case request for a handover. Pure; the personnummer and the PDF are passed in."""
  invoice, eligibility = ctx["invoice"], ctx["eligibility"]
  claim = eligibility["claim"]
  number = invoice["invoice_number"]
  return {
    "idempotencyKey": case_id,
    "invoice": {
      "ref": invoice["id"],
      "number": js_slice(number if number is not None else invoice["id"], 50),
      "issueDate": invoice["invoice_date"],
      "dueDate": invoice["due_date"],
      "currency": "SEK",
      "claimAmount": claim["amount"],
      "claimVatAmount": claim["vatAmount"],
      "claimRemaining": claim["remaining"],
      "reference": _trimmed(invoice["your_reference"], 100),
    },
    "startStep": start_step,
    "nextActionDate": None,
    "reminderFeeAgreed": eligibility["reminderFeeAgreed"],
    # Product decision 2026-10-04 (the provider's answer): the statutory rate applies; a contractual rate is not sent.
    "lateInterest": None,
    "priorPayments": prior_payments,
    # Credit notes make an invoice ineligible here (elig_credited), so none is outstanding.
    "priorCredits": [],
    "debtor": _debtor_for(cast(Row, ctx["customer"]), eligibility, personal_number),
    "document": {
      "filename": js_slice(document.filename, 255),
      "contentType": "application/pdf",
      "base64": document.base64,
      "sha256": document.sha256,
    },
  }


def _stored_submission(request: Mapping[str, Any], document_id: str) -> dict[str, Any]:
  """What submission_request holds while a handover is in flight: the request with personalNumber None and without the PDF bytes."""
  return {
    "request": {**request, "debtor": {**request["debtor"], "personalNumber": None}, "document": {**request["document"], "base64": ""}},
    "documentId": document_id,
    # The customer's personnummer was in the request: re-read and re-checked for a retry.
    "personalNumberSent": request["debtor"]["personalNumber"] is not None,
  }


def _preview_of(ctx: HandoverContext, start_step: str, connection: Mapping[str, Any]) -> dict[str, Any]:
  eligibility, customer = ctx["eligibility"], ctx["customer"]
  return {
    "invoice_id": ctx["invoice"]["id"],
    "invoice_number": ctx["invoice"]["invoice_number"],
    "customer_name": customer["name"] if customer else None,
    "claim_amount": eligibility["claim"]["amount"],
    "remaining_amount": eligibility["claim"]["remaining"],
    "overdue_days": eligibility["overdueDays"],
    "start_step": start_step,
    "reminder_fee_agreed": eligibility["reminderFeeAgreed"],
    "bank_check": ctx["bankCheck"]["outcome"],
    "provider": connection["display_name"],
  }


async def _fail_case(session: AsyncSession, row: Mapping[str, Any], error: CollectionsError, now: datetime) -> Row:
  """Store a provider refusal: the case closes as failed and keeps the code."""
  patch = {
    "submission_status": "failed",
    "submission_request": None,
    "is_open": False,
    "closed_at": iso_string(now),
    "actions": [],
    "sync_error": js_slice(error.code, 200),
  }
  [failed] = await update_rows(session, CollectionCase, patch, _CASES.c.id == row["id"])
  await append_case_events(session, failed, [{"kind": "sync_error", "label": error.code, "occurredAt": iso_string(now), "direction": "internal"}])
  return failed


_AMBIGUOUS_SUBMISSION_CODES = frozenset({CONNECTOR_PROTOCOL_ERROR, "CONNECTOR_IDEMPOTENCY_MISMATCH"})
"""Failures after which the provider may hold the case although the call failed: an answer that did not match the contract (Connect
acted, then answered in a shape we cannot read) and a key Connect already holds with another body. Such a case is never closed as
refused: it stays submitted, shows its error on the card and in Att göra, and is retried, so a claim the provider pursues is never
one the ledger forgot."""


def submission_stays_open(error: CollectionsError) -> bool:
  """Whether a failed submission stays submitted (retried) rather than closing as refused."""
  return error.retryable or error.code in _AMBIGUOUS_SUBMISSION_CODES


@dataclass(frozen=True, slots=True)
class Submission:
  case: Row
  registered: bool
  error: CollectionsError | None = None


async def submit_case(
  session: AsyncSession,
  row: Mapping[str, Any],
  connection: Mapping[str, Any],
  request: Mapping[str, Any],
  *,
  now: datetime,
  user_id: str | None,
  adapter_for: AdapterFor | None = None,
  log: Logger | None = None,
) -> Submission:
  """Send a case's request to the provider and store the answer. Shared by the first send and every retry, so both treat the answer
  the same way."""
  log = service_log(log, "collections/open-case")
  # The provider acts on the call: the submitted row must survive whatever fails after it.
  await land(session)
  # Outside the try: an installation without the adapter says nothing about the claim, so the case stays submitted.
  adapter = adapter_for_connection(adapter_for, connection)
  try:
    receipt = await adapter.open_case(call_context(row["company_id"], connection), request)
  except CollectionsError as error:
    if submission_stays_open(error):
      log.warning("collection case submission will be retried", caseId=row["id"], code=error.code)
      [waiting] = await update_rows(session, CollectionCase, {"sync_error": js_slice(error.code, 200)}, _CASES.c.id == row["id"])
      return Submission(waiting, registered=False, error=error)
    log.warning("collection case refused by the provider", caseId=row["id"], code=error.code)
    return Submission(await _fail_case(session, row, error, now), registered=False, error=error)
  async with session.begin_nested():
    # What the request already reported is recorded as forwarded before the case reads as registered, so the drain never reports it
    # a second time and removing one of those payments later reverts it at the provider.
    await seed_forwards_at_registration(session, row["id"], request)
    applied = await apply_case_snapshot(session, row, receipt["case"], now=now, user_id=user_id)
  return Submission(applied.row, registered=True)


async def _announce(session: AsyncSession, case: Mapping[str, Any], user_id: str) -> None:
  """The case is registered: a subscriber's failure does not undo it."""
  opened = CollectionCaseOpened(
    case_id=case["id"], invoice_id=case["invoice_id"], stage=case["stage"], origin=case["origin"], company_id=case["company_id"], user_id=user_id
  )
  try:
    async with session.begin_nested():
      await event_bus.emit(event(opened), session=session)
  except Exception as error:
    _default_log.warning("collection case event emit failed", caseId=case["id"], error=type(error).__name__)


async def _reserve(
  session: AsyncSession, deps: CollectionsServiceDeps, input_: Mapping[str, Any], ctx: HandoverContext, connection: Row, start_step: str, now: datetime
) -> Row | CollectionsRefusal:
  """Reserve the case: its id is the idempotency key and the provider's case reference."""
  attestations = input_.get("attestations") or {}
  eligibility, bank_check = ctx["eligibility"], ctx["bankCheck"]
  snapshot = bank_check_snapshot(
    bank_check,
    actor_user_id=deps.actor.user_id,
    bank_attested=bool(attestations.get("bank")) and bank_check["outcome"] != "pass",
    delivered_outcome="attested" if eligibility["deliveryAttestation"] else "delivered",
    imported_attestation=bool(attestations.get("imported")) and eligibility["deliveryAttestation"] == "imported",
    response_attestation=bool(attestations.get("response")) and eligibility["responseAttestation"] is not None,
  )
  values = {
    "company_id": deps.company_id,
    "invoice_id": ctx["invoice"]["id"],
    "connection_id": connection["id"],
    "origin": input_.get("origin") or "handover",
    "start_step": start_step,
    "submission_status": "preparing",
    "claim_amount": eligibility["claim"]["amount"],
    "bank_check": to_js_value(snapshot),
    "last_bank_checked_at": bank_check["checkedAt"],
    "opened_by": deps.actor.user_id,
    "opened_at": iso_string(now),
    "pending_operation_id": input_.get("pendingOperationId"),
    **({"id": input_["caseId"]} if input_.get("caseId") else {}),
  }
  try:
    async with session.begin_nested():
      return await insert_row(session, CollectionCase, values)
  except DBAPIError as error:
    if pg_error_code(error) == "23505":
      return refusal("COLLECTION_CASE_EXISTS")
    message = pg_error_message(error)
    if re.search(r"COLLECTION_CASE_(INVOICE|CONNECTION)_INVALID", message):
      return refusal("COLLECTION_NOT_ELIGIBLE", {"reason": message})
    raise


async def _release(session: AsyncSession, case_id: str) -> None:
  await session.execute(_CASES.delete().where(_CASES.c.id == case_id, _CASES.c.submission_status == "preparing"))


async def open_collection_case(deps: CollectionsServiceDeps, input_: Mapping[str, Any]) -> dict[str, Any]:
  now = deps.now() if deps.now else datetime.now(UTC)
  session, company_id = deps.session, deps.company_id
  user_id = deps.actor.user_id

  connection = await load_live_connection(session, company_id)
  refused = gate_refusal("handover", deps.facts, deps.env)
  if refused:
    return refused
  if connection is None:
    return refusal("COLLECTIONS_NOT_ACTIVE")
  # An installation without an adapter for the connection's route answers before anything is reserved.
  try:
    adapter_for_connection(deps.adapter_for, connection)
  except CollectionsError as error:
    return refusal(error.code)

  provider = await get_collections_provider(connection["route"])
  features = provider["features"] if provider else None
  dry_run = bool(input_.get("dryRun"))
  try:
    ctx = await load_handover_context(
      session,
      company_id,
      input_["invoiceId"],
      connection=connection,
      features=features,
      dismissed_transaction_ids=input_.get("dismissedTransactionIds") or (),
      purpose="collections_check" if dry_run else "collections_handover",
      user_id=user_id,
      now=now,
      log=deps.log,
    )
  except HandoverNotFoundError:
    return refusal("INVOICE_NOT_FOUND")

  problem = handover_refusal(ctx, input_, deps.channel)
  if problem:
    return problem
  prior_payments = prior_payments_for(ctx["invoice"], ctx["payments"])
  if prior_payments is None:
    return refusal("COLLECTION_PAYMENT_HISTORY_UNSUPPORTED")
  fee_agreed = ctx["eligibility"]["reminderFeeAgreed"]
  offered = features.get("startSteps") if features else None
  steps = start_steps_for(offered if offered is not None else ["reminder", "collection"], fee_agreed)
  default: CollectionsStartStep = connection["default_start_step"]
  start_step: CollectionsStartStep = input_.get("startStep") or resolve_start_step(default, steps) or default
  if start_step not in steps:
    return refusal(start_step_refusal_code(start_step, fee_agreed), {"start_step": start_step})
  if dry_run:
    return {"ok": True, "dryRun": True, "preview": _preview_of(ctx, start_step, connection)}

  reserved = await _reserve(session, deps, input_, ctx, connection, start_step, now)
  if reserved.get("ok") is False:
    return reserved

  # Anything that fails while the request is built never reached the provider, so the reservation is released rather than kept as
  # a failed case.
  document: HandoverDocument | HandoverDocumentError
  try:
    async with session.begin_nested():
      try:
        document = await resolve_handover_document(session, company_id=company_id, invoice_id=ctx["invoice"]["id"], user_id=user_id)
      except HandoverDocumentError as error:
        document = error
    if isinstance(document, HandoverDocumentError):
      await _release(session, reserved["id"])
      return refusal(document.code)
    personal_number = cast(Row, ctx["customer"])["personalNumber"]
    request = build_open_case_request(
      case_id=reserved["id"],
      ctx=ctx,
      start_step=start_step,
      prior_payments=prior_payments,
      personal_number=personal_number["digits"] if personal_number["status"] == "valid" else None,
      document=document,
    )
  except Exception:
    await _release(session, reserved["id"])
    raise
  submitted = {
    "submission_status": "submitted",
    "submission_request": to_js_value(_stored_submission(request, document.document_id)),
    "submission_attempts": reserved["submission_attempts"] + 1,
  }
  [row] = await update_rows(session, CollectionCase, submitted, _CASES.c.id == reserved["id"])

  result = await submit_case(session, row, connection, request, now=now, user_id=user_id, adapter_for=deps.adapter_for, log=deps.log)
  if result.registered:
    await _announce(session, result.case, user_id)
  if result.error and result.case["submission_status"] == "failed":
    return {"ok": False, "code": result.error.code, "status": 422, "upstream": result.error}
  return {"ok": True, "case": result.case, "registered": result.registered}


async def retry_submitted_case(
  session: AsyncSession, case_id: str, *, now: datetime | None = None, adapter_for: AdapterFor | None = None, log: Logger | None = None
) -> Submission | None:
  """Repeat a submitted case's request exactly (the sync cron, "Uppdatera status"): Connect answers a finished request with its
  first result and resumes an interrupted one, so a retry never creates a second case. The personnummer is read again from the
  customer, and the archived PDF is re-read and checked against the hash that was sent."""
  now = now or datetime.now(UTC)
  row = await load_case_by_id(session, None, case_id)
  if row is None or row["submission_status"] != "submitted" or not row["submission_request"]:
    return None
  stored = row["submission_request"]
  connection = await load_connection_by_id(session, row["company_id"], row["connection_id"])
  if connection is None:
    return None
  request, customer_id = stored["request"], stored["request"]["debtor"]["accountingDebtorRef"]

  personal_number: str | None = None
  if stored["personalNumberSent"]:
    customer = await read_row(
      session,
      "SELECT personal_number FROM customers WHERE company_id = CAST(:c AS uuid) AND id = CAST(:i AS uuid)",
      c=row["company_id"],
      i=customer_id,
    )
    revealed = reveal_debtor_personal_number(
      customer["personal_number"] if customer else None,
      now=now,
      today=today_iso_stockholm(now),
      purpose="collections_handover",
      customer_id=customer_id,
      user_id=None,
      log=log,
    )
    personal_number = revealed["digits"] if revealed["status"] == "valid" else None
  document = await read_archived_document(session, row["company_id"], stored["documentId"], request["document"]["sha256"])
  request = {
    **request,
    "debtor": {**request["debtor"], "personalNumber": personal_number},
    "document": {**request["document"], "base64": document.base64},
  }
  await update_rows(session, CollectionCase, {"submission_attempts": row["submission_attempts"] + 1}, _CASES.c.id == row["id"])
  result = await submit_case(session, row, connection, request, now=now, user_id=None, adapter_for=adapter_for, log=log)
  if result.registered and row["opened_by"]:
    await _announce(session, result.case, row["opened_by"])
  return result
