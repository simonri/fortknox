"""The payment reminders' routes (ports of src/app/api/reminders/..., invoicing.api.15), registered on the invoices router:

  GET, POST /reminders/automatic  Whether the reminders send themselves
  GET       /reminders/invoice-imported  Whether an invoice came from another system (Fortknox-only, as offer-dismissal)
  GET       /reminders/ladder     An invoice's place on the daily ladder
  GET       /reminders/offer-dismissal  Whether the caller put the list's offer away (Fortknox-only: the browser read it
                                  through supabase-js)
  GET       /reminders/overview   What the turn-on sheet and the invoice list's offer show
  GET       /reminders/pending-batch  The daily batch waiting for approval (Fortknox-only, as offer-dismissal)
  GET       /reminders/preview    The reminder mail as the customer would get it
  POST      /reminders/send       Remind the picked invoices now

GET /api/reminders/batch/cron is api.invoices.jobs' reminders_batch.
"""

from datetime import UTC, datetime
from typing import Annotated, Any, Literal, cast

from fastapi import Request
from starlette.responses import Response

from api.common.api_schemas._shared import Uuid
from api.common.errors import error_response_from_code
from api.common.port_stub import PortStub
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import OMIT, ZBool, ZodModel, max_len, min_len
from api.companies.capabilities import require_capability
from api.companies.entitlement_keys import CAPABILITY
from api.invoices import (
  reminders_automatic,
  reminders_dispatch,
  reminders_email_channel,
  reminders_enabled,
  reminders_invoice_ladder,
  reminders_overview,
  reminders_preview,
)
from api.invoices.collections_readiness import load_invoice_delivery_facts
from api.invoices.endpoints import _json, router
from api.invoices.reminders_facts import ReminderInvoiceNotFoundError
from api.invoices.reminders_pending_batch import read_pending_reminder_batch
from api.invoices.reminders_policy import ReminderLevel
from api.invoices.reminders_preview import NoInvoiceToPreviewError
from api.mailer.service import get_email_service
from api.onboarding import service as onboarding_service


class AutomaticRemindersSchema(ZodModel):
  enabled: ZBool


class ReminderInvoiceQuerySchema(ZodModel):
  invoice_id: Uuid


class ReminderOverviewQuerySchema(ZodModel):
  # summary: the switches and the offer's count (the invoice list); default: the whole sheet.
  view: Literal["summary", "full"] = OMIT


class ReminderPreviewQuerySchema(ZodModel):
  invoice_id: Uuid = OMIT
  level: Literal["1", "2", "3"] = OMIT


class SendRemindersSchema(ZodModel):
  # The invoices a person picked to remind now (the invoice page, or the turn-on sheet's older invoices).
  invoice_ids: Annotated[list[Uuid], min_len(1), max_len(50)]
  # The person saw that the bank was not synced in 24 hours (or none is connected) and sends anyway.
  bank_attested: ZBool = OMIT


@router.get("/reminders/automatic", summary="Read whether reminders send themselves", response_model=None)
@with_route_context("reminders.automatic_state")
async def get_automatic_reminders(request: Request, ctx: RouteContext) -> Response:
  """Whether the active company's reminders send themselves, and whether it may be offered (three clean batches in a row)."""
  return _json({"data": await reminders_automatic.load_automatic_reminder_state(ctx.session, ctx.company_id)})


@router.post("/reminders/automatic", summary="Turn automatic reminders on or off", response_model=None)
@with_route_context("reminders.automatic", require_admin=True)
async def set_automatic_reminders(request: Request, ctx: RouteContext) -> Response:
  """Let each day's reminders go out without approval when their bank check passed, or go back to approving every batch.
  Turning it on needs reminders on and the last three batches approved without changes; turning it off always works. Owner or
  administrator only, like approving a batch."""
  try:
    body = await validate_body(request, AutomaticRemindersSchema, log=ctx.log, operation="reminders.automatic")
  except ValidationFailed as e:
    return e.response
  outcome = await reminders_automatic.set_automatic_reminders(
    ctx.session, company_id=ctx.company_id, enabled=body.enabled, user_id=ctx.user.id, now=datetime.now(UTC)
  )
  if not outcome["ok"]:
    return error_response_from_code(outcome["code"], ctx.log, request_id=ctx.request_id)
  ctx.log.info("automatic reminders changed", enabled=body.enabled)
  return _json({"data": outcome["state"]})


@router.get("/reminders/invoice-imported", summary="Read whether an invoice was imported", response_model=None)
@with_route_context("reminders.invoice_imported")
async def get_reminder_invoice_imported(request: Request, ctx: RouteContext) -> Response:
  """Whether the invoice came from another system, by the same rows the reminder's own facts read: the send dialog warns that such
  an invoice may be long paid. An invoice of another company reads as not imported."""
  try:
    query = validate_query(request.query_params, ReminderInvoiceQuerySchema, log=ctx.log, operation="reminders.invoice_imported")
  except ValidationFailed as e:
    return e.response
  facts = await load_invoice_delivery_facts(ctx.session, ctx.company_id, query.invoice_id)
  return _json({"data": {"imported": facts["imported"]}})


@router.get("/reminders/ladder", summary="Read an invoice's place on the reminder ladder", response_model=None)
@with_route_context("reminders.ladder")
async def get_reminder_ladder(request: Request, ctx: RouteContext) -> Response:
  """Whether the daily ladder reminds the invoice by itself, and after which days, so the invoice page promises the schedule
  only where it holds."""
  try:
    query = validate_query(request.query_params, ReminderInvoiceQuerySchema, log=ctx.log, operation="reminders.ladder")
  except ValidationFailed as e:
    return e.response
  try:
    ladder = await reminders_invoice_ladder.load_invoice_reminder_ladder(ctx.session, ctx.company_id, query.invoice_id, now=datetime.now(UTC))
  except ReminderInvoiceNotFoundError:
    return error_response_from_code("INVOICE_NOT_FOUND", ctx.log, request_id=ctx.request_id)
  return _json({"data": ladder})


@router.get("/reminders/offer-dismissal", summary="Read whether the caller dismissed the reminders offer", response_model=None)
@with_route_context("reminders.offer_dismissal")
async def get_reminder_offer_dismissal(request: Request, ctx: RouteContext) -> Response:
  """Whether the caller put the invoice list's offer to turn reminders on away for the active company (POST /notices/dismiss)."""
  return _json({"data": {"dismissed": await reminders_overview.turn_on_offer_dismissed(ctx.session, ctx.company_id, ctx.user.id)}})


@router.get("/reminders/overview", summary="Read the reminders overview", response_model=None)
@with_route_context("reminders.overview")
async def get_reminder_overview(request: Request, ctx: RouteContext) -> Response:
  """Whether reminders can be turned on and are, the ladder's days, how many invoices are overdue, and the ones issued before
  reminders were on that a person may remind once, now. With view=summary only the switches and the count, so a visit to the
  invoice list costs a handful of queries."""
  try:
    query = validate_query(request.query_params, ReminderOverviewQuerySchema, log=ctx.log, operation="reminders.overview")
  except ValidationFailed as e:
    return e.response
  load = reminders_overview.load_reminder_summary if query.view == "summary" else reminders_overview.load_reminder_overview
  return _json({"data": await load(ctx.session, ctx.company_id, now=datetime.now(UTC))})


@router.get("/reminders/pending-batch", summary="Read the pending daily reminder batch", response_model=None)
@with_route_context("reminders.pending_batch")
async def get_pending_reminder_batch(request: Request, ctx: RouteContext) -> Response:
  """The batch waiting for approval with the items still in it, or null when there is none or it could not be read."""
  read = await read_pending_reminder_batch(ctx.session, ctx.company_id)
  if not read["ok"]:
    ctx.log.warning("pending reminder batch unread", error=read["error"]["message"])
    return _json({"data": None})
  return _json({"data": read["batch"]})


@router.get("/reminders/preview", summary="Preview a reminder mail", response_model=None)
@with_route_context("reminders.preview")
async def get_reminder_preview(request: Request, ctx: RouteContext) -> Response:
  """The reminder mail rendered with the send's own template. Without an invoice it shows the company's most recent overdue
  (else issued) invoice."""
  try:
    query = validate_query(request.query_params, ReminderPreviewQuerySchema, log=ctx.log, operation="reminders.preview")
  except ValidationFailed as e:
    return e.response
  try:
    preview = await reminders_preview.render_reminder_preview(
      ctx.session, ctx.company_id, invoice_id=query.invoice_id, level=cast(ReminderLevel, int(query.level)) if query.level else None, now=datetime.now(UTC)
    )
  except NoInvoiceToPreviewError:
    return error_response_from_code("REMINDER_NO_INVOICE_TO_PREVIEW", ctx.log, request_id=ctx.request_id)
  except ReminderInvoiceNotFoundError:
    return error_response_from_code("INVOICE_NOT_FOUND", ctx.log, request_id=ctx.request_id)
  return _json({"data": preview})


@router.post("/reminders/send", summary="Remind the picked invoices now", response_model=None)
@with_route_context("reminders.send", require_write=True)
async def send_reminders(request: Request, ctx: RouteContext) -> Response:
  """Remind the picked invoices, each at the level the policy decides. Every send decides the invoice again from fresh facts
  and checks the bank: a possible payment stops it, and a bank not synced in 24 hours stops it unless the person attested.
  Answers each invoice's outcome; nothing is sent twice for one level. Needs only the product switch, not the company's
  reminders toggle: a pick is a person's own decision."""
  try:
    body = await validate_body(request, SendRemindersSchema, log=ctx.log, operation="reminders.send")
  except ValidationFailed as e:
    return e.response
  if not reminders_enabled.reminders_sending_enabled():
    return error_response_from_code("REMINDERS_UNAVAILABLE", ctx.log, request_id=ctx.request_id)

  # The sandbox must never deliver a real email to a real customer.
  blocked = await onboarding_service.guard_sandbox(ctx.session, ctx.company_id)
  if blocked is not None:
    return blocked  # type: ignore[no-any-return]
  cap_blocked = await require_capability(ctx.session, ctx.company_id, CAPABILITY.email_send)
  if cap_blocked is not None:
    return cap_blocked
  email_service = get_email_service()
  if not email_service.is_configured():
    return error_response_from_code("INVOICE_SEND_EMAIL_NOT_CONFIGURED", ctx.log, request_id=ctx.request_id)

  channel = reminders_email_channel.create_email_reminder_channel(email_service)
  results: list[dict[str, Any]] = []
  for invoice_id in dict.fromkeys(body.invoice_ids):
    try:
      outcome = await reminders_dispatch.dispatch_reminder(
        ctx.session,
        company_id=ctx.company_id,
        invoice_id=invoice_id,
        actor_user_id=ctx.user.id,
        mode="manual",
        bank_attested=body.bank_attested is True,
        channel=channel,
        log=ctx.log,
      )
      results.append({"invoice_id": invoice_id, **outcome})
    except PortStub:
      raise
    except ReminderInvoiceNotFoundError:
      results.append({"invoice_id": invoice_id, "status": "skipped", "reason": "not_found"})
    except Exception as e:
      ctx.log.error("picked reminder failed", error=e, invoiceId=invoice_id)  # noqa: TRY400
      results.append({"invoice_id": invoice_id, "status": "failed", "code": "INTERNAL_ERROR", "outcomeUnknown": True})
  return _json({"data": {"results": results}})
