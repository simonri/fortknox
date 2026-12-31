"""The Bolagsverket integration: digital inlämning av årsredovisning (port of src/extensions/general/bolagsverket/index.ts).

api.annual_report generates the iXBRL document without this integration, which adds the Bolagsverket leg: the grunduppgifter prefill,
kontrollera, inlämning till eget utrymme, the händelseprenumeration and its webhook. A deployment without a certificate leaves it off
and files by hand with the downloaded .xhtml. It needs an avtal with Bolagsverket and an Expisoft or Steria organisationscertifikat for
acceptans and produktion (Anslutningsanvisning 5-6); the test environment needs neither, only a firewall opening.

Served by the /extensions/ext dispatcher at /extensions/ext/bolagsverket/<path>. Settings: FORTKNOX_BOLAGSVERKET_ENV (test, accept or prod;
also the ceiling of the `environment` a company may set for itself, so settings alone never reach the platform certificate's access to
production), _CLIENT_CERT, _CLIENT_KEY, _CA and _FILING_ENABLED."""

import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from api.accounts.ops import db_message
from api.annual_report.capabilities import connected_filing_public_released
from api.bookkeeping.rows import pg_row
from api.common.db.context import DBContext, set_session_context
from api.common.errors import error_response_from_code
from api.common.js_error import error_message, js_str
from api.common.js_json import json_parse
from api.common.logger import create_logger
from api.common.zod import ZodModel, ZodValidationError, parse, zod_output
from api.company_lookup.bolagsverket import submission_service
from api.company_lookup.bolagsverket.client import BolagsverketApiError, BolagsverketClient, config_from_env, is_bolagsverket_environment
from api.company_lookup.bolagsverket.schemas import PollSchema, RevisionsberattelseSchema, RevisorUndertecknareSchema, SubmitSchema, UndertecknareSchema
from api.company_lookup.bolagsverket.submission_service import (
  BolagsverketSubmissionError,
  ServiceDeps,
  SubmitParams,
  SubmitRevisionsberattelseParams,
  Undertecknare,
  get_orgnr,
)
from api.company_lookup.bolagsverket.types import BolagsverketEnvironment
from api.company_lookup.repository import BolagsverketRepository
from api.integrations.types import ApiRouteDefinition, ApiRouteHandler, Extension, ExtensionContext
from api.mailer.standard_webhook import node_base64_decode
from api.settings import settings

# Who may file and poll.
_WRITE_ROLES = frozenset({"owner", "admin", "member"})
_ENV_ORDER: dict[BolagsverketEnvironment, int] = {"test": 0, "accept": 1, "prod": 2}
_ABSOLUTE_URL = re.compile(r"^https?://")

log = structlog.get_logger("ext:bolagsverket")
# The webhook has no ExtensionContext to log through.
webhook_log = create_logger("ext:bolagsverket")

type _Handler = Callable[[Request, ExtensionContext], Awaitable[Response]]


def _refusal(ctx: ExtensionContext, code: str, *, reason: str | None = None, **answer: Any) -> Response:
  return error_response_from_code(code, log.bind(companyId=ctx.company_id, userId=ctx.user_id), request_id=ctx.request_id, reason=reason, **answer)


def _data(value: Any) -> Response:
  return JSONResponse({"data": value})


def _environment_ceiling() -> BolagsverketEnvironment:
  return settings.BOLAGSVERKET_ENV if is_bolagsverket_environment(settings.BOLAGSVERKET_ENV) else "test"


async def _resolve_environment(ctx: ExtensionContext) -> BolagsverketEnvironment:
  """The environment the company files in: its own setting, which must be a known one at or below the deployment's ceiling (a member with
  access to the settings must not point a hosted tenant at prod and ride the platform's certificate), else the ceiling."""
  read = await BolagsverketRepository(ctx.session, ctx.company_id).read_settings()
  if read.error is not None:
    raise RuntimeError(f"Failed to resolve Bolagsverket environment: {db_message(read.error)}")
  blob = read.first["value"] if read.first else None
  configured = blob.get("environment") if isinstance(blob, dict) else None
  ceiling = _environment_ceiling()
  if configured is None or configured == "":
    return ceiling
  if not is_bolagsverket_environment(configured):
    raise BolagsverketSubmissionError(
      "BOLAGSVERKET_INVALID_ENVIRONMENT",
      f"Invalid environment setting '{js_str(configured)}'.",
      {"configured": js_str(configured), "allowed": ["test", "accept", "prod"]},
    )
  if _ENV_ORDER[configured] > _ENV_ORDER[ceiling]:
    raise BolagsverketSubmissionError(
      "BOLAGSVERKET_ENV_NOT_ALLOWED",
      f"Environment setting '{configured}' exceeds the BOLAGSVERKET_ENV ceiling '{ceiling}'.",
      {"configured": configured, "ceiling": ceiling},
    )
  return configured


async def _client_for(ctx: ExtensionContext) -> BolagsverketClient:
  """SECURITY: the certificate comes from the deployment's settings alone, never from extension_data, which every member can read."""
  return BolagsverketClient(config_from_env(environment=await _resolve_environment(ctx)))


async def _write_role_refusal(ctx: ExtensionContext) -> Response | None:
  """Filing is a write whose effect lands at Bolagsverket, so the role is checked here too, behind the dispatcher's own gate."""
  read = await BolagsverketRepository(ctx.session, ctx.company_id).read_member_role(ctx.user_id)
  if read.error is not None:
    return _refusal(ctx, "INTERNAL_ERROR", reason=f"company_members role lookup failed: {db_message(read.error)}")
  if read.first is None or read.first["role"] not in _WRITE_ROLES:
    return _refusal(ctx, "BOLAGSVERKET_FORBIDDEN")
  return None


def _error_response(error: Exception, ctx: ExtensionContext) -> Response:
  if isinstance(error, BolagsverketSubmissionError):
    details = {"details": error.details} if error.details is not None else {}
    return _refusal(ctx, error.code, reason=error.message, **details)
  if isinstance(error, BolagsverketApiError):
    return _refusal(
      ctx,
      "BOLAGSVERKET_API_ERROR",
      reason=error.message,
      status=error.status if 400 <= error.status < 600 else 502,
      details={"upstream_message": error.message, "upstream_status": error.status},
    )
  message = error_message(error)
  return _refusal(ctx, "INTERNAL_ERROR", reason=message, details={"message": message})


def _route(handler: _Handler) -> ApiRouteHandler:
  """A route in a company context, answering its failures as _error_response words them."""

  async def handle(request: Request, ctx: ExtensionContext | None) -> Response:
    if ctx is None:
      raise RuntimeError("Bolagsverket's routes run in a company context")
    try:
      return await handler(request, ctx)
    except Exception as error:
      return _error_response(error, ctx)

  return handle


# ── Reads ─────────────────────────────────────────────────────────────────────────────────────────────────────────


async def _status(_request: Request, ctx: ExtensionContext) -> Response:
  environment = await _resolve_environment(ctx)
  config = config_from_env()
  return _data(
    {
      "environment": environment,
      "environment_ceiling": _environment_ceiling(),
      "has_certificate": bool(config.client_cert_pem and config.client_key_pem),
      "filing_enabled": connected_filing_public_released(),
    }
  )


async def _grunduppgifter(_request: Request, ctx: ExtensionContext) -> Response:
  client = await _client_for(ctx)
  return _data(await client.get_grunduppgifter(await get_orgnr(ctx.session, ctx.company_id)))


async def _arendestatus(_request: Request, ctx: ExtensionContext) -> Response:
  client = await _client_for(ctx)
  return _data(await client.get_arendestatus(await get_orgnr(ctx.session, ctx.company_id)))


async def _list_submissions(request: Request, ctx: ExtensionContext) -> Response:
  fiscal_period_id = next(iter(request.query_params.getlist("fiscal_period_id")), None)
  try:
    period = str(UUID(fiscal_period_id)) if fiscal_period_id else None
  except ValueError:
    return _refusal(ctx, "INTERNAL_ERROR", reason="submissions list failed: fiscal_period_id is not a uuid")
  read = await BolagsverketRepository(ctx.session, ctx.company_id).list_submissions(period)
  if read.error is not None:
    return _refusal(ctx, "INTERNAL_ERROR", reason=f"submissions list failed: {db_message(read.error)}")
  return _data([pg_row(row) for row in read.rows])


# ── Filing ────────────────────────────────────────────────────────────────────────────────────────────────────────


async def _filing_body[T: ZodModel](request: Request, ctx: ExtensionContext, schema: type[T]) -> T | Response:
  """The body of a filing, or why it may not go on: the release gate, the role, the body itself and the address of the webhook."""
  if not connected_filing_public_released():
    return _refusal(ctx, "BOLAGSVERKET_NOT_RELEASED")
  forbidden = await _write_role_refusal(ctx)
  if forbidden is not None:
    return forbidden
  try:
    body: T = parse(schema, json_parse(await request.body()))
  except (ValueError, RecursionError, ZodValidationError) as error:
    message = str(error) if isinstance(error, ZodValidationError) else "Ogiltig begäran"
    return _refusal(ctx, "VALIDATION_ERROR", reason=message, details={"message": message})
  # The subscription registers this address with Bolagsverket: a missing or relative one would register a broken endpoint there.
  if not _ABSOLUTE_URL.match(settings.API_BASE_URL):
    return _refusal(
      ctx,
      "BOLAGSVERKET_CONFIG_MISSING",
      reason="FORTKNOX_API_BASE_URL is missing or not an absolute URL",
      details={"missing": "FORTKNOX_API_BASE_URL"},
    )
  return body


async def _deps(ctx: ExtensionContext) -> ServiceDeps:
  return ServiceDeps(session=ctx.session, client=await _client_for(ctx), app_url=settings.API_BASE_URL, log=ctx.log)


def _undertecknare(body: UndertecknareSchema | RevisorUndertecknareSchema) -> Undertecknare:
  return Undertecknare(**body.model_dump())


def _outcome(result: Mapping[str, Any]) -> Response:
  """Bolagsverket marks idnummer as a technical correlation value that must not be shown to end users: it stays in the filing record, for
  matching the webhooks."""
  return _data({key: value for key, value in result.items() if key != "idnummer"})


async def _submit(request: Request, ctx: ExtensionContext) -> Response:
  body = await _filing_body(request, ctx, SubmitSchema)
  if isinstance(body, Response):
    return body
  try:
    return _outcome(
      await submission_service.submit_arsredovisning(
        await _deps(ctx),
        SubmitParams(company_id=ctx.company_id, user_id=ctx.user_id, **{**zod_output(body), "undertecknare": _undertecknare(body.undertecknare)}),
      )
    )
  except Exception as error:
    ctx.log.error("bolagsverket submission failed", error)  # noqa: TRY400 (the TS log line)
    raise


async def _submit_revisionsberattelse(request: Request, ctx: ExtensionContext) -> Response:
  """The revisionsberättelse after an årsredovisning filed kompletteras."""
  body = await _filing_body(request, ctx, RevisionsberattelseSchema)
  if isinstance(body, Response):
    return body
  fields = zod_output(body)
  xhtml = node_base64_decode(fields.pop("fil")).decode("utf-8", errors="replace")
  try:
    return _outcome(
      await submission_service.submit_revisionsberattelse(
        await _deps(ctx),
        SubmitRevisionsberattelseParams(
          company_id=ctx.company_id, user_id=ctx.user_id, xhtml=xhtml, **{**fields, "undertecknare": _undertecknare(body.undertecknare)}
        ),
      )
    )
  except Exception as error:
    ctx.log.error("bolagsverket revisionsberattelse submission failed", error)  # noqa: TRY400 (the TS log line)
    raise


# ── Händelser ─────────────────────────────────────────────────────────────────────────────────────────────────────


async def _webhook(request: Request, _ctx: ExtensionContext | None) -> Response:
  """The händelsemeddelanden (GUIDE 5.4.5 and Appendix D). Bolagsverket authenticates with the `auth` header set at subscription time,
  checked against bolagsverket_subscriptions. Accounted wrote with the service role: the request's session acts as the system."""
  try:
    message = json_parse(await request.body())
  except (ValueError, RecursionError):
    return JSONResponse({"ok": False, "reason": "invalid json"}, 400)
  session: AsyncSession = request.state.async_session
  await set_session_context(session, DBContext(actor_type="system", actor_label="bolagsverket-webhook"))
  result = await submission_service.handle_webhook(session, message, request.headers.get("auth"), webhook_log)
  return JSONResponse(result.body, result.status)


async def _poll_events(request: Request, ctx: ExtensionContext) -> Response:
  """Fetch the händelser Bolagsverket keeps (about a year), in case webhook deliveries were missed (GUIDE 5.4.4)."""
  forbidden = await _write_role_refusal(ctx)
  if forbidden is not None:
    return forbidden
  try:
    body: PollSchema = parse(PollSchema, json_parse(await request.body()))
  except (ValueError, RecursionError, ZodValidationError):
    body = PollSchema()
  client = await _client_for(ctx)
  orgnr = await get_orgnr(ctx.session, ctx.company_id)
  url = await BolagsverketRepository(ctx.session, ctx.company_id).subscription_url(orgnr, client.environment)
  if url is None:
    return _refusal(ctx, "BOLAGSVERKET_NO_SUBSCRIPTION")
  svar = await client.hamta_handelser(url=url, orgnr=[orgnr], fromtidpunkt=zod_output(body).get("fromtidpunkt") or None)
  for message in svar["meddelanden"]:
    await submission_service.apply_handelse(ctx.session, message, [ctx.company_id], ctx.log)
  return _data({"applied": len(svar["meddelanden"])})


bolagsverket_extension = Extension(
  id="bolagsverket",
  name="Bolagsverket: digital årsredovisning",
  version="1.0.0",
  api_routes=[
    ApiRouteDefinition("GET", "/status", _route(_status)),
    ApiRouteDefinition("GET", "/grunduppgifter", _route(_grunduppgifter)),
    ApiRouteDefinition("GET", "/arendestatus", _route(_arendestatus)),
    ApiRouteDefinition("GET", "/submissions", _route(_list_submissions)),
    ApiRouteDefinition("POST", "/submissions", _route(_submit)),
    ApiRouteDefinition("POST", "/revisionsberattelse", _route(_submit_revisionsberattelse)),
    ApiRouteDefinition("POST", "/webhook", _webhook, skip_auth=True),
    ApiRouteDefinition("POST", "/poll-events", _route(_poll_events)),
  ],
)
