"""GET and POST /deduction-backfill of the arcim-migration integration: the post-migration ROT/RUT step (port of
src/extensions/general/arcim-migration/lib/deduction-backfill-routes.ts).

The dispatcher enforces sign-in, MFA and company membership; both POST modes also need write access: the preview uses the
company's Visma connection, and apply books vouchers."""

from decimal import Decimal
from typing import Final, Literal
from uuid import UUID

import structlog
from fastapi.encoders import jsonable_encoder
from pydantic import ConfigDict
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from api.auth.service import read_only_response, require_write_permission
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import ZodModel
from api.integrations.types import ApiRouteDefinition, ExtensionContext
from api.migration_providers import deduction_backfill
from api.migration_providers.deduction_backfill import DeductionBackfillContext, DeductionBackfillRefusal
from api.parties.register import json_number

# The runner hands its logger to the chart-of-accounts service, which takes a structlog one.
_run_log = structlog.get_logger("ext:arcim-migration:deduction-backfill")

RUN_BUDGET_MS: Final = 600_000
"""A run that hits it stops cleanly and reports progress; running it again continues."""

_REFUSALS: Final[dict[DeductionBackfillRefusal, tuple[int, str, str]]] = {
  "NOT_APPLICABLE": (404, "Företaget har inga fakturor flyttade från Visma.", "The company has no invoices moved from Visma."),
  "IMPORT_RUNNING": (
    409,
    "Flytten från Visma pågår fortfarande. Vänta tills den är klar och försök igen.",
    "The move from Visma is still running. Wait until it has finished and try again.",
  ),
  "RECONNECT_REQUIRED": (409, "Anslut Visma igen för att hämta fakturornas uppgifter.", "Connect Visma again to fetch the invoice details."),
  "DIFFERENT_COMPANY": (
    409,
    "Visma-anslutningen gäller ett annat företag än det som flyttades hit.",
    "The Visma connection is for a different company than the one moved here.",
  ),
}


class _RunSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  mode: Literal["preview", "apply"]


def _error(status: int, code: str, message: str, message_en: str) -> JSONResponse:
  return JSONResponse({"error": {"code": f"MIGRATED_DEDUCTION_{code}", "message": message, "message_en": message_en}}, status_code=status)


def _failure() -> JSONResponse:
  return _error(
    500,
    "FAILED",
    "Skattereduktionerna kunde inte hämtas. Inget har ändrats som inte redan var klart, försök igen.",
    "The tax deductions could not be fetched. Nothing that was not already done has changed, try again.",
  )


async def status(_request: Request, ctx: ExtensionContext) -> Response:
  """GET /deduction-backfill: whether the step applies to the company, and whether an import is still running."""
  try:
    applicable = await deduction_backfill.has_visma_invoice_source(ctx.session, ctx.company_id)
    import_running = await deduction_backfill.is_provider_import_running(ctx.session, ctx.company_id) if applicable else False
  except Exception as error:
    ctx.log.error("deduction backfill status failed", error)  # noqa: TRY400 (the TS log line)
    return _failure()
  return JSONResponse({"data": {"applicable": applicable, "importRunning": import_running}}, headers={"Cache-Control": "no-store"})


async def run(request: Request, ctx: ExtensionContext) -> Response:
  """POST /deduction-backfill {mode}: the run's report."""
  try:
    body = await validate_body(request, _RunSchema)
  except ValidationFailed as failed:
    return failed.response
  company_id, user_id = UUID(ctx.company_id), UUID(ctx.user_id)
  write = await require_write_permission(ctx.session, user_id, company_id=company_id)
  if not write.ok:
    return write.response or read_only_response()
  try:
    result = await deduction_backfill.run_deduction_backfill(
      DeductionBackfillContext(ctx.session, company_id, user_id, _run_log), mode=body.mode, budget_ms=RUN_BUDGET_MS
    )
  except Exception as error:
    ctx.log.error("deduction backfill run failed", error, {"mode": body.mode})  # noqa: TRY400 (the TS log line)
    return _failure()
  if isinstance(result, str):
    http_status, message, message_en = _REFUSALS[result]
    return _error(http_status, result, message, message_en)
  return JSONResponse({"data": jsonable_encoder(result, custom_encoder={Decimal: json_number})})


deduction_backfill_routes = [
  ApiRouteDefinition(method="GET", path="/deduction-backfill", handler=status),
  ApiRouteDefinition(method="POST", path="/deduction-backfill", handler=run, require_write=True),
]
