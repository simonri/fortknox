"""The company's own Kivra and Billo mailboxes (ports of src/app/api/digital-mailboxes/**):

  GET    /digital-mailboxes                            What each provider can do for the company, and its connection to each
  POST   /digital-mailboxes/{provider}/receive         Start reading the mailbox into the Inkorg
  DELETE /digital-mailboxes/{provider}/receive         Stop reading it
  GET    /digital-mailboxes/{provider}/representative  What the "Skapa Billo-brevlåda" dialog shows
  POST   /digital-mailboxes/{provider}/send            Register the company as a sender
  DELETE /digital-mailboxes/{provider}/send            Stop sending
  POST   /digital-mailboxes/{provider}/sync            "Hämta nu"

GET /digital-mailboxes/cron is the actor `notifications.digital_mailboxes` (jobs.py). No answer carries the provider's keys or the
company's ids at the provider.
"""

from typing import Annotated, Any

from fastapi import APIRouter, Request
from starlette.responses import Response

from api.common.errors import error_response_from_code
from api.common.http import private_no_store
from api.common.js_error import error_message
from api.common.js_json import json_parse
from api.common.route_context import RouteContext, with_route_context
from api.common.zod import ZodModel, ZodValidationError, ZString, js_trim, max_len, min_len, parse, trim
from api.common.zod import email as zod_email
from api.notifications.digital_mailboxes import company_mailbox, connect, connections, providers, receive
from api.notifications.digital_mailboxes.identifiers import phone_to_e164
from api.notifications.digital_mailboxes.types import DIGITAL_MAILBOX_PROVIDERS, is_digital_mailbox_provider
from api.supplier_invoices.inbox_common import respond

router = APIRouter(tags=["digital-mailboxes"])


class BilloConnectBody(ZodModel):
  """Billo needs a reachable representative; the personnummer comes from the admin's BankID login, never from the body."""

  email: Annotated[ZString, trim(), zod_email(), max_len(254)]
  phone: Annotated[ZString, trim(), min_len(6), max_len(32)]


def _data(data: Any) -> Response:
  return private_no_store(respond({"data": data}))


def _refused(ctx: RouteContext, code: str, reason: str | None = None) -> Response:
  return error_response_from_code(code, ctx.log, request_id=ctx.request_id, reason=reason)


def _unknown_provider(ctx: RouteContext) -> Response:
  return _refused(ctx, "DIGITAL_MAILBOX_UNKNOWN_PROVIDER")


def _provider_failed(ctx: RouteContext, provider: str, err: Exception) -> Response:
  """The provider's text stays in the log; the person reads the code's sentence."""
  ctx.log.warning("digital mailbox provider call failed", provider=provider, reason=error_message(err))
  return _refused(ctx, "DIGITAL_MAILBOX_PROVIDER_FAILED")


def _summary(connection: connections.Connection | None) -> dict[str, Any] | None:
  return connections.summarise_connection(connection) if connection else None


async def _read_json(request: Request) -> Any:
  """An empty body is `{}`; one that is not JSON is None, which no schema takes."""
  raw = await request.body()
  if not js_trim(raw.decode("utf-8", errors="replace")):
    return {}
  try:
    return json_parse(raw)
  except (ValueError, RecursionError):
    return None


@router.get("/digital-mailboxes", summary="List the digital mailbox connections", response_model=None)
@with_route_context("digital_mailboxes.list")
async def list_digital_mailboxes(request: Request, ctx: RouteContext) -> Response:
  """What Kivra and Billo can do for the active company and its connection to each. With `?company_mailbox=1`, and while Kivra is not
  connected for receiving, Kivra's answer also says whether the company already has a mailbox there (`has`, `none` or `unknown`): one
  call to the provider, so only the list of mailboxes asks for it."""
  availability = providers.digital_mailbox_availability(ctx.company_id)
  rows = {row["provider"]: row for row in await connections.list_connections(ctx.session, ctx.company_id)}
  answers: dict[str, dict[str, Any]] = {
    provider: {"available": availability[provider], "connection": _summary(rows.get(provider))} for provider in DIGITAL_MAILBOX_PROVIDERS
  }
  if next(iter(request.query_params.getlist("company_mailbox")), None) == "1":
    match = await company_mailbox.kivra_company_mailbox_for_company(ctx.session, ctx.company_id, answers["kivra"]["connection"])
    if match:
      answers["kivra"]["company_mailbox"] = match
  return _data({"providers": answers})


@router.post("/digital-mailboxes/{provider}/receive", summary="Connect a digital mailbox", response_model=None)
@with_route_context("digital_mailboxes.receive.connect", require_admin=True)
async def connect_digital_mailbox(request: Request, ctx: RouteContext, provider: str) -> Response:
  """Start reading the company's mailbox into the Inkorg.

  - kivra: no body. Answers the connection and, until Kivra confirms the activation, the onboarding_url where the admin activates
    Fortknox.
  - billo: `{ email, phone }` of the representative. Creates the company's Billo business mailbox with the admin (BankID-verified) as
    its representative and starts reading it.
  """
  if not is_digital_mailbox_provider(provider):
    return _unknown_provider(ctx)
  if provider == "kivra":
    outcome = await connect.connect_kivra_receive(ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log)
    if not outcome["ok"]:
      return _refused(ctx, outcome["code"], outcome.get("reason"))
    return _data({"connection": _summary(outcome["data"]["connection"]), "onboarding_url": outcome["data"]["onboardingUrl"]})

  try:
    body: BilloConnectBody = parse(BilloConnectBody, await _read_json(request))
  except ZodValidationError as err:
    fields = [".".join(str(part) for part in issue.path) for issue in err.issues]
    return error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id, details={"fields": fields})
  phone = phone_to_e164(body.phone)
  if not phone:
    return error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id, details={"fields": ["phone"]})
  outcome = await connect.connect_billo_receive(
    ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, representative={"email": body.email, "phone": phone}, log=ctx.log
  )
  if not outcome["ok"]:
    return _refused(ctx, outcome["code"], outcome.get("reason"))
  return _data({"connection": _summary(outcome["data"]), "onboarding_url": None})


@router.delete("/digital-mailboxes/{provider}/receive", summary="Disconnect a digital mailbox", response_model=None)
@with_route_context("digital_mailboxes.receive.disconnect", require_admin=True)
async def disconnect_digital_mailbox(ctx: RouteContext, provider: str) -> Response:
  """Stop reading the mailbox. Billo's enrolment is ended at Billo; a Kivra company switches Fortknox off in Kivra itself. What was
  already filed stays (BFL 7 kap)."""
  if not is_digital_mailbox_provider(provider):
    return _unknown_provider(ctx)
  try:
    connection = await connect.disconnect_receive(ctx.session, company_id=ctx.company_id, provider=provider, log=ctx.log)
  except Exception as err:
    return _provider_failed(ctx, provider, err)
  return _data({"connection": _summary(connection)})


@router.get("/digital-mailboxes/{provider}/representative", summary="Preview the Billo representative", response_model=None)
@with_route_context("digital_mailboxes.representative", require_admin=True)
async def get_digital_mailbox_representative(ctx: RouteContext, provider: str) -> Response:
  """What the "Skapa Billo-brevlåda" dialog shows before anything leaves Fortknox: the company's name and address as Billo will get
  them, and the admin as the representative (BankID name, whether a BankID personnummer is on file, their email). The personnummer
  itself is never answered. Billo only: Kivra's onboarding happens at Kivra."""
  if provider != "billo":
    return _unknown_provider(ctx)
  preview = await connect.billo_representative_preview(ctx.session, ctx.user.id)
  identity = await connect.load_company_identity(ctx.session, ctx.company_id)
  company = identity and {
    "name": identity["name"],
    "org_number": identity["orgNumber"],
    "address_line1": identity["addressLine1"],
    "postal_code": identity["postalCode"],
    "city": identity["city"],
  }
  representative = {"name": preview["name"], "has_bankid": preview["hasBankIdPersonnummer"], "email": ctx.user.email}
  return _data({"representative": representative, "company": company})


@router.post("/digital-mailboxes/{provider}/send", summary="Start sending to digital mailboxes", response_model=None)
@with_route_context("digital_mailboxes.send.activate", require_admin=True)
async def activate_digital_mailbox_sending(ctx: RouteContext, provider: str) -> Response:
  """Register the company as a sender at the provider, so its invoices and payslips can be sent to recipients' mailboxes. Idempotent."""
  if not is_digital_mailbox_provider(provider):
    return _unknown_provider(ctx)
  outcome = await connect.activate_sending(ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, provider=provider, log=ctx.log)
  if not outcome["ok"]:
    return _refused(ctx, outcome["code"], outcome.get("reason"))
  return _data({"connection": _summary(outcome["data"])})


@router.delete("/digital-mailboxes/{provider}/send", summary="Stop sending to digital mailboxes", response_model=None)
@with_route_context("digital_mailboxes.send.deactivate", require_admin=True)
async def deactivate_digital_mailbox_sending(ctx: RouteContext, provider: str) -> Response:
  """Stop sending through the provider from Fortknox."""
  if not is_digital_mailbox_provider(provider):
    return _unknown_provider(ctx)
  connection = await connect.deactivate_sending(ctx.session, company_id=ctx.company_id, provider=provider)
  return _data({"connection": _summary(connection)})


@router.post("/digital-mailboxes/{provider}/sync", summary="Read a digital mailbox now", response_model=None)
@with_route_context("digital_mailboxes.sync", require_write=True)
async def sync_digital_mailbox(ctx: RouteContext, provider: str) -> Response:
  """Read the company's mailbox at once instead of at the next cron run; a Kivra connection still waiting for its activation is looked
  up first. Files at most one run's worth (the rest follows with the cron)."""
  if not is_digital_mailbox_provider(provider):
    return _unknown_provider(ctx)
  configured = providers.get_digital_mailbox_providers().get(provider)
  receiver = configured.get("receiver") if configured else None
  if receiver is None:
    return _refused(ctx, "DIGITAL_MAILBOX_NOT_CONFIGURED")

  connection = await connections.get_connection(ctx.session, ctx.company_id, provider)
  if connection and connection["receive_state"] == "pending" and provider == "kivra":
    identity = await connect.load_company_identity(ctx.session, ctx.company_id)
    if identity and identity["orgNumber"]:
      activation = await connect.activate_pending_kivra(ctx.session, configured, connection, identity["orgNumber"], ctx.log)
      # Why the company may not read the inbox is the answer, not "not connected yet".
      if not activation["ok"]:
        return _refused(ctx, activation["code"])
      connection = activation["data"] or connection
  if not connection or connection["receive_state"] != "active":
    state = connection["receive_state"] if connection else "off"
    return error_response_from_code("DIGITAL_MAILBOX_NOT_CONNECTED", ctx.log, request_id=ctx.request_id, details={"state": state})

  try:
    result = await receive.sync_connection(
      ctx.session,
      connection=connection,
      receiver=receiver,
      actor={"type": "user", "user_id": str(ctx.user.id), "label": "Kivra" if provider == "kivra" else "Billo"},
      log=ctx.log,
    )
  except receive.InboxUnavailableError:
    return _refused(ctx, "DIGITAL_MAILBOX_INBOX_UNAVAILABLE")
  except Exception as err:
    return _provider_failed(ctx, provider, err)
  return _data(result)
