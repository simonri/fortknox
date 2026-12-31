"""The email extension's API routes (port of src/extensions/general/email/index.ts), served by the /extensions/ext
dispatcher at /extensions/ext/email/<path>: the company's own sending domain, and Resend's delivery webhook.

The outbound mail service the TS registered here is api.mailer.provider's (folded into the platform mailer).
"""

from typing import Annotated, Any
from uuid import UUID

from pydantic import ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import Response

from api.common.db.context import DBContext, set_session_context
from api.common.js_error import error_message
from api.common.logger import create_logger
from api.common.zod import OMIT, ZodModel, ZodValidationError, max_len, min_len, parse, trim
from api.companies import capabilities
from api.companies.entitlement_keys import CAPABILITY
from api.companies.permissions import user_is_company_admin
from api.integrations.types import ApiRouteDefinition, Extension, ExtensionContext
from api.invoices.delivery_recipient_statuses import annotate_unmatched_report_detail, is_destructive_delivery_status, unmatched_report_recipients
from api.mail import delivery_webhook, repository, sending_domains
from api.mail.delivery_webhook import ResendDeliverySignatureError
from api.mail.sending_domains import SendingDomainResult
from api.mailer.delivery_reports import ProviderDeliveryReport, apply_delivery_report
from api.onboarding import service as onboarding
from api.supplier_invoices.inbox_common import BodyError, read_json, respond, unauthorized, zod_error_message

log = create_logger("email-delivery-webhook")


class ClaimSendingDomainSchema(ZodModel):
  """Length-capped only: real validation (punycode, hostname shape, blocklist) lives in api.mail.sending_domains."""

  domain: Annotated[str, trim(), min_len(1), max_len(255)]


class PatchSendingDomainSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  sender_local_part: Annotated[str, trim(), min_len(1), max_len(64)] = OMIT
  sender_name: Annotated[str, trim(), max_len(120)] | None = OMIT
  enabled: bool = OMIT


async def _parsed(request: Request, schema: Any) -> Any:
  """`Schema.parse(await request.json())`, raising BodyError with the thrown error's message."""
  raw = await read_json(request)
  try:
    return parse(schema, raw)
  except ZodValidationError as e:
    raise BodyError(zod_error_message(e)) from e


# ── /sending-domain ───────────────────────────────────────────────────────────────────────────────────────────────


async def _guard_write(ctx: ExtensionContext) -> Response | None:
  """The sending-domain writes' preamble: the opt-in capability grant (403 capability_blocked when missing; the read
  answers `available: false` instead), the owner/admin role and the sandbox block (anonymous demo accounts must not
  register domains in our Resend account). The response to send, or None to proceed."""
  blocked = await capabilities.require_capability(ctx.session, ctx.company_id, CAPABILITY.custom_sender_domain)
  if blocked is not None:
    return blocked
  if not await user_is_company_admin(ctx.session, UUID(ctx.company_id), UUID(ctx.user_id)):
    return respond({"error": "Behörighet saknas."}, 403)
  if await onboarding.is_sandbox_company(ctx.session, UUID(ctx.company_id)):
    return respond({"error": "Egen avsändardomän är inte tillgänglig i sandlådan."}, 403)
  return None


def _answer(result: SendingDomainResult) -> Response:
  """The row, or the helper's Swedish sentence plus its structured-errors `code` when it has one (a provider failure,
  crm#1288), so the page and agents can tell an outage at the provider from a mistake."""
  if result.ok:
    return respond({"data": result.data})
  return respond({"error": result.error, **({"code": result.code} if result.code else {})}, result.status)


async def read_sending_domain(_request: Request, ctx: ExtensionContext | None) -> Response:
  if ctx is None:
    return unauthorized()
  # The settings page asks this on every visit to learn whether to show the section at all, and the grant is opt-in, so
  # "no" is the answer for nearly every company: a 200 that says so, not a refusal. The writes still refuse.
  if not await capabilities.has_capability(ctx.session, ctx.company_id, CAPABILITY.custom_sender_domain):
    return respond({"data": None, "available": False})
  try:
    # None when the company has no sending domain: the UI renders the claim form then.
    return respond({"data": await sending_domains.get_sending_domain(ctx.session, UUID(ctx.company_id))})
  except Exception as err:
    return respond({"error": error_message(err) or "Failed to load sending domain"}, 500)


async def claim_sending_domain(request: Request, ctx: ExtensionContext | None) -> Response:
  if ctx is None:
    return unauthorized()
  if (denied := await _guard_write(ctx)) is not None:
    return denied
  try:
    body = await _parsed(request, ClaimSendingDomainSchema)
  except BodyError as err:
    return respond({"error": err.message}, 400)
  return _answer(await sending_domains.claim_sending_domain(ctx.session, UUID(ctx.company_id), UUID(ctx.user_id), body.domain))


async def verify_sending_domain(_request: Request, ctx: ExtensionContext | None) -> Response:
  if ctx is None:
    return unauthorized()
  if (denied := await _guard_write(ctx)) is not None:
    return denied
  return _answer(await sending_domains.check_sending_domain_verification(ctx.session, UUID(ctx.company_id)))


async def update_sending_domain(request: Request, ctx: ExtensionContext | None) -> Response:
  if ctx is None:
    return unauthorized()
  if (denied := await _guard_write(ctx)) is not None:
    return denied
  try:
    body = await _parsed(request, PatchSendingDomainSchema)
  except BodyError as err:
    return respond({"error": err.message}, 400)
  patch = body.model_dump(exclude_unset=True)
  return _answer(await sending_domains.update_sending_domain_settings(ctx.session, UUID(ctx.company_id), UUID(ctx.user_id), patch))


async def remove_sending_domain(_request: Request, ctx: ExtensionContext | None) -> Response:
  if ctx is None:
    return unauthorized()
  if (denied := await _guard_write(ctx)) is not None:
    return denied
  return _answer(await sending_domains.remove_sending_domain(ctx.session, UUID(ctx.company_id), UUID(ctx.user_id)))


# ── POST /delivery-status ─────────────────────────────────────────────────────────────────────────────────────────


async def _detail_with_unmatched_recipients(session: AsyncSession, report: ProviderDeliveryReport) -> str | None:
  """A bounce can name an address outside the send: a forward target the customer never told us about, or no address at
  all. The delivery-level outcome is then recorded but no recipient flips, and the row reads "bounced" over a list of
  delivered recipients. Read the send's addresses once and say who the report was for, domain only. A failed read keeps
  the plain detail: this is a diagnostic, never a reason to make the provider retry."""
  if not is_destructive_delivery_status(report.status):
    return report.detail
  fetched = await repository.read_delivery_recipients(session, report.provider_message_id)
  if fetched.error is not None:
    log.warn("could not read delivery recipients for a provider report", {"status": report.status, "error": fetched.error["message"]})
    return report.detail
  if (row := fetched.first) is None:
    return report.detail
  unmatched = unmatched_report_recipients({column: addresses or [] for column, addresses in row.items()}, report.recipients)
  return annotate_unmatched_report_detail(report.status, report.detail, report.recipients, unmatched)


async def _domain_updated(session: AsyncSession, data: dict[str, Any]) -> Response:
  """domain.updated, applied to the company sending-domain row (needs the event type subscribed on the Resend webhook;
  harmless when it isn't)."""
  event = {key: data[key] for key in ("id", "status", "records") if key in data}
  outcome = await sending_domains.apply_sending_domain_status_from_webhook(session, event)
  # A database error must not be acknowledged: Svix retries non-2xx with backoff, exactly the recovery wanted.
  if outcome == "error":
    log.error("failed to apply domain status", None, {"domainId": data.get("id")})
    return respond({"error": "Failed to record domain status"}, 500)
  if outcome == "no_match":
    return respond({"data": {"applied": False, "reason": "no_matching_domain"}})
  return respond({"data": {"applied": True}})


async def delivery_status(request: Request, _ctx: ExtensionContext | None) -> Response:
  """Whether a sent invoice email actually arrived (Svix-signed, no user auth). Resend pushes every event of the account
  here, including mail that is not a tracked invoice delivery: unmatched reports are acknowledged and dropped so they are
  not retried forever. Accounted wrote with the service role: the request's session acts as the system."""
  if not delivery_webhook.is_delivery_webhook_configured():
    log.error("RESEND_DELIVERY_WEBHOOK_SECRET is not configured", None)
    return respond({"error": "Delivery webhook not configured"}, 503)

  raw_body = (await request.body()).decode("utf-8", errors="replace")
  try:
    event = delivery_webhook.verify_delivery_webhook(raw_body, request.headers)
  except ResendDeliverySignatureError:
    return respond({"error": "Invalid signature"}, 401)
  except Exception as err:
    log.error("delivery webhook verification failed", err)  # noqa: TRY400 (the TS log line)
    return respond({"error": "Verification failed"}, 500)

  session: AsyncSession = request.state.async_session
  await set_session_context(session, DBContext(actor_type="system", actor_label="resend-delivery"))

  if event.get("type") == "domain.updated":
    return await _domain_updated(session, event["data"])

  report = delivery_webhook.to_delivery_report(event)
  if report is None:
    return respond({"data": {"applied": False, "reason": "ignored_event"}})

  detail = await _detail_with_unmatched_recipients(session, report)
  try:
    async with session.begin_nested():
      # The invoice delivery or the reminder that carries the message id.
      applied = await apply_delivery_report(session, "resend", report, detail)
  except Exception as error:
    log.error("failed to apply delivery status", error, {"status": report.status})  # noqa: TRY400 (the TS log line)
    return respond({"error": "Failed to record delivery status"}, 500)

  if applied.applied is None:
    return respond({"data": {"applied": False, "reason": "no_matching_delivery"}})
  log.info("delivery status applied", {"target": applied.applied, "id": str(applied.id), "status": report.status})
  return respond({"data": {"applied": True}})


email_extension = Extension(
  id="email",
  name="E-post",
  version="1.0.0",
  api_routes=[
    ApiRouteDefinition(method="GET", path="/sending-domain", handler=read_sending_domain),
    ApiRouteDefinition(method="POST", path="/sending-domain", handler=claim_sending_domain),
    ApiRouteDefinition(method="POST", path="/sending-domain/verify", handler=verify_sending_domain),
    ApiRouteDefinition(method="PATCH", path="/sending-domain", handler=update_sending_domain),
    ApiRouteDefinition(method="DELETE", path="/sending-domain", handler=remove_sending_domain),
    ApiRouteDefinition(method="POST", path="/delivery-status", handler=delivery_status, skip_auth=True),
  ],
)
