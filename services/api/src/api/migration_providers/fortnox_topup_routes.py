"""PUT /fortnox-topup of the arcim-migration integration: the nightly top-up's switch on a Fortnox connection (port of
src/extensions/general/arcim-migration/lib/fortnox-topup-routes.ts; the top-up is fortnox_topup).

The dispatcher enforces sign-in, MFA and company membership, and refuses a viewer before the handler runs (require_write),
as every other write of the connection: whoever may import through it may turn this on, and the night's imports are
theirs."""

from datetime import UTC, datetime
from typing import Annotated

import structlog
from pydantic import ConfigDict
from sqlalchemy import text
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from api.common import zod
from api.common.errors import error_response_from_code
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import ZBool, ZodModel, ZString
from api.integrations.types import ApiRouteDefinition, ExtensionContext
from api.migration_providers.fortnox_topup import FORTNOX_SIE_PROGRAM, FORTNOX_TOPUP_KEY, read_fortnox_topup
from api.sie.append import appendable_sie_years

log = structlog.get_logger("ext:arcim-migration:fortnox-topup")


class _ToggleSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  consentId: Annotated[ZString, zod.uuid()]
  enabled: ZBool


async def _refusal(ctx: ExtensionContext, consent_id: str) -> Response | None:
  """Turning it on needs a working Fortnox connection and a year to add to."""
  found = await ctx.session.execute(
    text("SELECT provider, status FROM provider_consents WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"),
    {"id": consent_id, "c": ctx.company_id},
  )
  consent = found.mappings().one_or_none()
  if consent is None or consent["status"] != 1:
    return error_response_from_code("PROVIDER_CONSENT_NOT_FOUND", log, request_id=ctx.request_id, details={"consentId": consent_id})
  if consent["provider"] != "fortnox":
    return error_response_from_code(
      "VALIDATION_ERROR",
      log,
      request_id=ctx.request_id,
      message_sv="Nattlig hämtning av nya verifikationer finns bara för en Fortnox-anslutning.",
      message_en="The nightly fetch of new vouchers is only available for a Fortnox connection.",
      details={"field": "consentId", "reason": "not_fortnox"},
    )
  # Refused at once rather than at night: a top-up with no year to add to would only stop.
  if not await appendable_sie_years(ctx.session, ctx.company_id, FORTNOX_SIE_PROGRAM):
    return error_response_from_code("PROVIDER_TOPUP_NO_OPEN_YEAR", log, request_id=ctx.request_id)
  return None


async def switch(request: Request, ctx: ExtensionContext) -> Response:
  """PUT /fortnox-topup {consentId, enabled}: what the connection shows after it."""
  try:
    body = await validate_body(request, _ToggleSchema)
  except ValidationFailed as failed:
    return failed.response
  try:
    # Turning it off needs nothing, also when the connection is gone.
    refused = await _refusal(ctx, body.consentId) if body.enabled else None
    if refused is not None:
      return refused
    changed_at = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    await ctx.settings.set(FORTNOX_TOPUP_KEY, {"enabled": body.enabled, "consentId": body.consentId, "changedBy": ctx.user_id, "changedAt": changed_at})
    return JSONResponse({"data": await read_fortnox_topup(ctx.settings, ctx.session, ctx.company_id)})
  except Exception as error:
    ctx.log.error("fortnox top-up switch failed", error, {"enabled": body.enabled})  # noqa: TRY400 (the TS log line)
    return error_response_from_code("INTERNAL_ERROR", log, request_id=ctx.request_id)


fortnox_topup_routes = [ApiRouteDefinition(method="PUT", path="/fortnox-topup", handler=switch, require_write=True)]
