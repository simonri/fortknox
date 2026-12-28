"""An invoice's collection case (ports of src/app/api/invoices/[id]/collection/..., invoicing.api.15), registered on the
invoices router:

  GET  /invoices/{invoice_id}/collection                    The case with its trail, and what a dialog needs
  POST /invoices/{invoice_id}/collection                    Skicka till inkasso
  POST /invoices/{invoice_id}/collection/actions            An action on the open case
  POST /invoices/{invoice_id}/collection/forwards           Retry or resolve a payment report that failed
  POST /invoices/{invoice_id}/collection/possible-payments  A possible payment that pays something else
"""

from datetime import UTC, date, datetime
from typing import Annotated, Any, Literal

from fastapi import Request
from sqlalchemy import text
from starlette.responses import Response

from api.common.api_schemas._shared import IsoDate, Uuid
from api.common.errors import error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import OMIT, ZBool, ZMoney, ZodModel, ZString, gte, lte, max_len, refine
from api.invoices import (
  collection_forwarding,
  collections,
  collections_bank_sweep,
  collections_case,
  collections_case_actions,
  collections_case_routes,
  invoice_collection,
)
from api.invoices.collection_forward_hook import schedule_collection_forward_drain
from api.invoices.collections_stages import withdraw_fee_info
from api.invoices.collections_start_step import resolve_start_step, start_steps_for
from api.invoices.endpoints import _is_zod_uuid, _json, router


def _is_calendar_date(value: str) -> bool:
  """z.iso.date(): a day that exists (the pattern is IsoDate's)."""
  try:
    date.fromisoformat(value)
  except ValueError:
    return False
  return True


class CollectionQuerySchema(ZodModel):
  # "1": the handover dialog is open; answer whether and how the invoice can be handed over.
  readiness: Literal["0", "1"] = OMIT
  # Bank rows the person marked as not a payment of this invoice.
  dismissed: Annotated[ZString, max_len(4000)] = OMIT


class OpenCollectionSchema(ZodModel):
  start_step: Literal["reminder", "collection"] | None = None
  expected_remaining: Annotated[ZMoney, gte(0), lte(1_000_000_000)]
  bank_attested: ZBool = OMIT
  delivery_attested: ZBool = OMIT
  imported_attested: ZBool = OMIT
  response_attested: ZBool = OMIT
  dismissed_transaction_ids: Annotated[list[Uuid], max_len(200)] = OMIT


# @accounted/connect-contract's collectionsActionSchema.
CollectionsAction = Literal[
  "start",
  "pause",
  "resume",
  "withdraw",
  "dispute",
  "contest_dispute",
  "approve_step",
  "already_paid",
  "confirm_not_paid",
  "approve_legal_action",
  "decline_legal_action",
]


class CollectionActionSchema(ZodModel):
  action: CollectionsAction
  step: Literal["reminder", "collection"] | None = None
  message: Annotated[ZString, max_len(2000)] | None = None
  until: Annotated[IsoDate, refine(_is_calendar_date, "Invalid ISO date")] | None = None
  bank_attested: ZBool = OMIT
  dismissed_transaction_ids: Annotated[list[Uuid], max_len(200)] = OMIT
  # withdraw: the person saw the fee line (the provider may charge after its free days).
  fee_acknowledged: ZBool = OMIT


class ForwardActionSchema(ZodModel):
  forward_id: Uuid
  # retry: send a failed report or revert again; resolve: a person handled it, drop it from Att göra.
  action: Literal["retry", "resolve"]


class PossiblePaymentSchema(ZodModel):
  hit_id: Uuid
  # dismiss: the bank row pays something else, not this invoice.
  action: Literal["dismiss"]


def _refused(code: str, ctx: RouteContext) -> Response:
  return error_response_from_code(code, ctx.log, request_id=ctx.request_id)


async def _visible_invoice(ctx: RouteContext, invoice_id: str) -> Any:
  """The company's invoice (its date, for the reminder fee rule), or None when it has no such invoice."""
  found = await ctx.session.execute(
    text("SELECT id, invoice_date FROM invoices WHERE company_id = :c AND id = CAST(:i AS uuid)"), {"c": ctx.company_id, "i": invoice_id}
  )
  return found.one_or_none()


def _default_start_step(connection: Any, provider: Any, invoice_date: date | None) -> str | None:
  """The step the overdue banner's button names: the company's default as this invoice can take it (no reminder without an
  agreed reminder fee), so the label does not change once the dialog's checks load."""
  if connection is None:
    return None
  terms_since = connection["reminder_fee_terms_since"]
  agreed = bool(terms_since) and invoice_date is not None and str(invoice_date) >= str(terms_since)
  offered = provider["features"].get("startSteps") if provider else None
  if offered is None:
    offered = ["reminder", "collection"]
  default: str | None = connection["default_start_step"]
  return resolve_start_step(default, start_steps_for(offered, agreed)) or default  # type: ignore[arg-type]


@router.get("/invoices/{invoice_id}/collection", summary="Get an invoice's collection case", response_model=None)
@with_route_context("invoice.collection.get")
async def get_invoice_collection(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """The invoice's case (open, or the latest closed or refused one) with its trail, refreshed from the provider at most once a
  minute, plus where the start entry points stand. With ?readiness=1 (a dialog is open) also, for a handover, the checklist, the
  claim and the bank check, and, for an escalation of an open case, the escalation check. Reading a case serves open work: it
  renders whatever the start gates say."""
  if not _is_zod_uuid(invoice_id):
    return _refused("VALIDATION_ERROR", ctx)
  try:
    query = validate_query(request.query_params, CollectionQuerySchema, log=ctx.log, operation="invoice.collection.get")
  except ValidationFailed as e:
    return e.response
  invoice = await _visible_invoice(ctx, invoice_id)
  if invoice is None:
    return _refused("INVOICE_NOT_FOUND", ctx)

  availability = await collections.get_collections_availability(ctx.session, ctx.company_id, env=collections.read_collections_env())
  provider, connection = availability["provider"], availability["connection"]
  case = await invoice_collection.load_invoice_case(ctx.session, ctx.company_id, invoice_id, refresh=True, log=ctx.log)
  connection_row = await collections.load_live_connection(ctx.session, ctx.company_id) if connection else None

  is_open = case is not None and case["isOpen"]
  handover = case is None or not is_open or case["stage"] == "invoice_sent"
  dismissed = [i for i in (query.dismissed or "").split(",") if _is_zod_uuid(i)]
  readiness = escalation = None
  if query.readiness == "1" and handover and availability["start"] == "ready":
    readiness = await invoice_collection.load_invoice_readiness(ctx.session, ctx.company_id, invoice_id, dismissed, user_id=ctx.user.id, log=ctx.log)
  # An open case waiting for an escalation (approve the next step, "it is not paid"): the same check the commit runs, shown when
  # the dialog opens. Decisions on an open case are obligations, so no start gate here.
  if query.readiness == "1" and not handover:
    escalation = await invoice_collection.load_case_escalation_check(ctx.session, ctx.company_id, invoice_id, dismissed, log=ctx.log)

  free_days = provider["features"].get("withdrawFreeDays") if provider else None
  data = {
    "availability": {
      "start": availability["start"],
      "enabled": availability["enabled"],
      "capability": availability["capability"],
      "sandbox": availability["sandbox"],
      "obligations": availability["obligations"],
      "displayName": availability["displayName"],
      "markUrl": availability["markUrl"],
      "portalUrl": provider.get("portalUrl") if provider else None,
      "feeSummarySv": provider.get("feeSummarySv") if provider else None,
      "withdrawFreeDays": free_days,
      "connection": {
        "state": connection["state"],
        "ladderMode": connection["ladderMode"],
        "ladderDaysAfterDue": connection_row["ladder_days_after_due"] if connection_row else None,
        "defaultStartStep": _default_start_step(connection_row, provider, invoice.invoice_date),
      }
      if connection
      else None,
    },
    "case": case,
    # The withdraw dialog's fee line: shown, and confirmed, once the provider's free days have passed.
    "withdrawFee": withdraw_fee_info(case["openedAt"], free_days, datetime.now(UTC)) if case is not None and is_open else None,
    "readiness": readiness,
    "escalation": escalation,
  }
  return _json({"data": data}, headers={"Cache-Control": "no-store"})


@router.post("/invoices/{invoice_id}/collection", summary="Send an invoice to collection", response_model=None)
@with_route_context("invoice.collection.open", require_write=True)
async def open_invoice_collection(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """Skicka till inkasso. Runs every check again at commit (eligibility, the bank check, the amount the person saw), takes the
  attestations only from this browser session, reserves the case and hands the invoice over. An invoice the provider only
  delivered gets its reminders started on the same claim instead."""
  if not _is_zod_uuid(invoice_id):
    return _refused("VALIDATION_ERROR", ctx)
  try:
    body = await validate_body(request, OpenCollectionSchema, log=ctx.log, operation="invoice.collection.open")
  except ValidationFailed as e:
    return e.response
  if await _visible_invoice(ctx, invoice_id) is None:
    return _refused("INVOICE_NOT_FOUND", ctx)
  deps = await collections_case_routes.web_case_service_deps(ctx, collections.read_collections_env())
  outcome = await collections_case_actions.hand_over_invoice(
    deps,
    {
      "invoiceId": invoice_id,
      "startStep": body.start_step,
      "expectedRemaining": body.expected_remaining,
      "attestations": {
        "bank": body.bank_attested,
        "delivery": body.delivery_attested,
        "imported": body.imported_attested,
        "response": body.response_attested,
      },
      "dismissedTransactionIds": body.dismissed_transaction_ids,
    },
  )
  return await _case_response(outcome, ctx, lambda: {"registered": outcome.get("registered", True)})


@router.post("/invoices/{invoice_id}/collection/actions", summary="Act on an invoice's collection case", response_model=None)
@with_route_context("invoice.collection.action", require_write=True)
async def act_on_invoice_collection(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """Pause (optionally until a date), resume, withdraw, dispute, contest, or a decision the provider waits for. Only the actions
  the provider's last snapshot offers are accepted. "The customer has paid" is answered by booking the payment, never sent as an
  action, and starting reminders on a delivered invoice is a handover (POST .../collection): `start` is refused here."""
  if not _is_zod_uuid(invoice_id):
    return _refused("VALIDATION_ERROR", ctx)
  try:
    body = await validate_body(request, CollectionActionSchema, log=ctx.log, operation="invoice.collection.action")
  except ValidationFailed as e:
    return e.response
  deps = await collections_case_routes.web_case_service_deps(ctx, collections.read_collections_env())
  outcome = await collections_case_actions.run_case_action(
    deps,
    {
      "invoiceId": invoice_id,
      "action": body.action,
      "step": body.step,
      "message": body.message,
      "until": body.until,
      "attestations": {"bank": body.bank_attested},
      "dismissedTransactionIds": body.dismissed_transaction_ids,
      "feeAcknowledged": body.fee_acknowledged,
    },
  )
  return await _case_response(outcome, ctx, dict)


async def _case_response(outcome: dict[str, Any], ctx: RouteContext, extra: Any) -> Response:
  if not outcome["ok"]:
    return await collections_case_routes.case_refusal_response(outcome, ctx)
  if outcome.get("dryRun"):
    return _json({"data": {"preview": outcome["preview"]}})
  events = await collections_case.load_case_events(ctx.session, outcome["case"]["id"])
  return _json({"data": {"case": collections_case.case_view(outcome["case"], events), **extra()}})


@router.post("/invoices/{invoice_id}/collection/forwards", summary="Retry or resolve a collection payment report", response_model=None)
@with_route_context("invoice.collection.forward", require_write=True)
async def act_on_collection_forward(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """A person's answer to a payment or credit note the provider was not told about, or took in only in part."""
  if not _is_zod_uuid(invoice_id):
    return _refused("VALIDATION_ERROR", ctx)
  try:
    body = await validate_body(request, ForwardActionSchema, log=ctx.log, operation="invoice.collection.forward")
  except ValidationFailed as e:
    return e.response
  outcome = await collection_forwarding.act_on_forward_issue(
    ctx.session, company_id=ctx.company_id, invoice_id=invoice_id, forward_id=str(body.forward_id), action=body.action, user_id=ctx.user.id
  )
  if not outcome["ok"]:
    return _refused(outcome["code"], ctx)
  if body.action == "retry":
    schedule_collection_forward_drain(ctx.company_id)
  return _json({"data": {"case": await invoice_collection.load_invoice_case(ctx.session, ctx.company_id, invoice_id, refresh=False, log=ctx.log)}})


@router.post("/invoices/{invoice_id}/collection/possible-payments", summary="Dismiss a possible payment of an invoice", response_model=None)
@with_route_context("invoice.collection.possible_payment", require_write=True)
async def dismiss_collection_possible_payment(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """The bank row pays something else. The case stays paused until the person resumes it."""
  if not _is_zod_uuid(invoice_id):
    return _refused("VALIDATION_ERROR", ctx)
  try:
    body = await validate_body(request, PossiblePaymentSchema, log=ctx.log, operation="invoice.collection.possible_payment")
  except ValidationFailed as e:
    return e.response
  outcome = await collections_bank_sweep.dismiss_possible_payment(
    ctx.session, company_id=ctx.company_id, invoice_id=invoice_id, hit_id=str(body.hit_id), user_id=ctx.user.id
  )
  if not outcome["ok"]:
    return _refused(outcome["code"], ctx)
  return _json({"data": {"case": await invoice_collection.load_invoice_case(ctx.session, ctx.company_id, invoice_id, refresh=False, log=ctx.log)}})
