"""GET /invoice-completion and POST /invoice-completion/retry of the arcim-migration integration (port of
src/extensions/general/arcim-migration/lib/invoice-completion-routes.ts): the block that holds a company's invoice-row
pass, and the user's explicit retry once they have acted on it. The dispatcher enforces MFA, company membership and write
access; the retry checks write access here as well."""

from typing import Annotated
from uuid import UUID

from pydantic import ConfigDict
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from api.accounts.ops import attempt
from api.auth.service import read_only_response, require_write_permission
from api.common.errors import error_response_from_code
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import ZodModel, ZString, uuid
from api.integrations.types import ApiRouteDefinition, ExtensionContext
from api.invoices import completion_work
from api.migration_providers.route_common import response_log
from api.parties.rpc import RpcError


class _RetrySchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  consentId: Annotated[ZString, uuid()]
  blockId: Annotated[ZString, uuid()]


def _failure(status: int) -> JSONResponse:
  return JSONResponse(
    {
      "error": {
        "code": f"INVOICE_COMPLETION_{status}",
        "message": "Fakturaraderna kunde inte hämtas. Dina sparade framsteg finns kvar.",
        "message_en": "Invoice rows could not be retrieved. Your saved progress is preserved.",
      }
    },
    status_code=status,
  )


async def status(_request: Request, ctx: ExtensionContext) -> Response:
  """GET /invoice-completion."""
  try:
    data = await completion_work.invoice_completion_block_status(ctx.session, ctx.company_id)
  except RpcError as error:
    ctx.log.error("invoice completion status failed", error)  # noqa: TRY400 (the TS log line)
    return _failure(500)
  return JSONResponse({"data": data}, headers={"Cache-Control": "no-store"})


async def retry(request: Request, ctx: ExtensionContext) -> Response:
  """POST /invoice-completion/retry. The cron owns scheduling: a click never starts a full migration."""
  try:
    body = await validate_body(request, _RetrySchema)
  except ValidationFailed as failed:
    return failed.response
  write = await require_write_permission(ctx.session, UUID(ctx.user_id), company_id=UUID(ctx.company_id))
  if not write.ok:
    return write.response or read_only_response()
  consent = await attempt(
    ctx.session,
    """SELECT id FROM provider_consents
        WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND status = 1 AND provider = 'fortnox'""",
    {"id": body.consentId, "c": ctx.company_id},
  )
  if consent.error is not None:
    return _failure(500)
  if consent.first is None:
    return _failure(404)
  try:
    queued = await completion_work.retry_invoice_completion_work(ctx.session, ctx.company_id, consent.first["id"], body.blockId)
  except RpcError as error:
    if "PROVIDER_AUTH_EXPIRED" in error.message:
      return error_response_from_code("PROVIDER_AUTH_EXPIRED", response_log)
    ctx.log.error("invoice completion retry failed", error)  # noqa: TRY400 (the TS log line)
    return _failure(500)
  if not queued:
    return _failure(409)
  return JSONResponse({"data": {"queued": True}}, status_code=202)


invoice_completion_routes = [
  ApiRouteDefinition(method="GET", path="/invoice-completion", handler=status),
  ApiRouteDefinition(method="POST", path="/invoice-completion/retry", handler=retry),
]
