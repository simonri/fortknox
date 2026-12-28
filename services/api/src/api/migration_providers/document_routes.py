"""POST /import-documents of the arcim-migration integration (port of src/extensions/general/arcim-migration/index.ts):
fetch the source system's underlag and link each to its verifikat.

Best effort and re-runnable, one time-budgeted slice per call, because the providers' APIs are rate limited and a full
sweep is hundreds of downloads. `{dryRun: true}` previews the match plan without downloading or writing.
"""

from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from api.accounts.ops import attempt
from api.bookkeeping.rows import pg_row
from api.bookkeeping.sie_import_in_place import SIE_IMPORT_IN_PLACE_SQL
from api.common.errors import error_response_from_code
from api.integrations.types import ExtensionContext
from api.migration_providers import import_documents as sweep
from api.migration_providers import provider_client
from api.migration_providers.document_import_run import (
  Summary,
  continuation_cursor,
  document_import_driven_by_server,
  document_import_run_facts,
  document_import_run_still_current,
  read_document_import_run,
  record_document_import_needs_reconnect,
  record_document_import_slice,
)
from api.migration_providers.import_documents import FortnoxDocumentScopesRequiredError, ProviderConnectionRefusedError
from api.migration_providers.provider_errors import FortnoxApiError, ProviderCallError, fortnox_error_message
from api.migration_providers.provider_oauth import fortnox_document_scopes_approved
from api.migration_providers.route_common import provider_failure_response, response_log
from api.supplier_invoices.inbox_common import BodyError, read_json


def _short_string(value: Any, longest: int) -> str | None:
  return value if isinstance(value, str) and 0 < len(value) <= longest else None


async def import_documents(request: Request, ctx: ExtensionContext) -> Response:
  """POST /import-documents."""
  try:
    raw = await read_json(request)
  except BodyError:
    raw = None
  body = raw if isinstance(raw, dict) else {}
  consent_id = body.get("consentId")
  dry_run = body.get("dryRun") is True
  # The resume point an earlier partial answer gave; anything else restarts from the top, which is always safe:
  # already-archived receipts are skipped by hash.
  cursor = _short_string(body.get("cursor"), 256)
  run = _short_string(body.get("run"), 64)
  if not consent_id:
    return JSONResponse({"error": "consentId is required"}, status_code=400)

  # The run the server keeps, read once before the slice for two rules (crm#1581). An unreadable summary lets the slice
  # run from the tab's cursor: at worst it repeats files, which converge on one row.
  kept = None
  if not dry_run:
    try:
      kept = await read_document_import_run(ctx.settings)
    except Exception as error:
      ctx.log.warn("arcim import-documents could not read the kept run", {"reason": str(error)})
  # The server carries a run on once its tab leaves it silent. While it does, a tab's slice would be a second chain over
  # the same files.
  if kept and document_import_driven_by_server(kept) and await _server_keeps_run(ctx, kept, consent_id):
    ctx.log.info("arcim import-documents refused: the server is continuing the run", {"cursor": cursor, "scanned": kept["scanned"], "total": kept["total"]})
    return error_response_from_code("PROVIDER_IMPORT_DOCUMENTS_RUNNING_ON_SERVER", response_log)
  # The kept run owns the resume point of its own tab only (same run id): a tab still looping on an older run must not
  # jump into a newer one, or the newer run would skip the files in between.
  own_run = kept if kept and cursor is not None and run is not None and kept["startedAt"] == run else None

  try:
    result = await sweep.import_provider_documents(
      ctx.session, company_id=ctx.company_id, user_id=ctx.user_id, consent_id=consent_id, dry_run=dry_run, cursor=cursor, saved_run=own_run
    )
  except Exception as error:
    return await _refused(ctx, error, own_run=own_run, dry_run=dry_run, cursor=cursor, run=run)

  # Where this slice really started: the same rule the import applied.
  start_cursor = continuation_cursor(own_run, result["provider"], cursor)
  counted = ("total", "scanned", "linked", "skipped", "unmatched", "failed", "locked", "partial", "nextCursor")
  ctx.log.info(
    "arcim import-documents completed",
    {"companyId": ctx.company_id, "dryRun": dry_run, "cursor": cursor, "startCursor": start_cursor, **{key: result.get(key) for key in counted}},
  )
  # Keep the run's outcome past this tab (crm#1410). The files are linked either way, so a failed write never fails the
  # slice.
  recorded = None
  if not dry_run:
    try:
      recorded = await record_document_import_slice(ctx.settings, result, start_cursor, {"driver": "browser", "consentId": consent_id, "run": run})
    except Exception as error:
      ctx.log.warn("arcim import-documents run summary not stored", {"reason": str(error)})
  # The run this slice counts for, for the tab to send back: the one it joined or started, else the one it named.
  return JSONResponse({"success": True, "dryRun": dry_run, "result": {**result, "run": recorded["startedAt"] if recorded else run}})


async def _server_keeps_run(ctx: ExtensionContext, run: Summary, consent_id: str) -> bool:
  """Whether the server keeps the run for this request's connection, on the facts its worker reads. A request on another
  connection, or after a newer connection or ledger import, starts a run of its own. Facts that cannot be read leave
  the server's hold standing."""
  try:
    accepted = [c for c in await provider_client.list_consents(ctx.session, ctx.company_id) if c["status"] == 1]
    ledger = await attempt(
      ctx.session,
      f"SELECT imported_at, created_at FROM sie_imports WHERE company_id = CAST(:c AS uuid) AND {SIE_IMPORT_IN_PLACE_SQL} ORDER BY created_at DESC LIMIT 1",
      {"c": ctx.company_id},
    )
    if ledger.error is not None:
      raise ledger.error
    facts = document_import_run_facts(run, accepted, pg_row(ledger.first) if ledger.first else None)
    return facts["connection"] is not None and facts["connection"]["id"] == consent_id and document_import_run_still_current(run, facts)
  except Exception as error:
    ctx.log.warn("arcim import-documents could not read the run facts", {"reason": str(error)})
    return True


def _reconnect_code(error: Exception) -> str | None:
  """The provider refused the connection itself: the token is dead, or the files need a permission it lacks."""
  if isinstance(error, ProviderConnectionRefusedError):
    return error.code
  if isinstance(error, ProviderCallError) and error.code == "PROVIDER_AUTH_EXPIRED":
    return error.code
  if isinstance(error, FortnoxDocumentScopesRequiredError) and fortnox_document_scopes_approved():
    return error.code
  return None


async def _refused(ctx: ExtensionContext, error: Exception, *, own_run: Summary | None, dry_run: bool, cursor: str | None, run: str | None) -> Response:
  refusal = error.refusal if isinstance(error, FortnoxDocumentScopesRequiredError) else {}
  reconnect_code = _reconnect_code(error)
  if reconnect_code:
    # The customer's next step, not our fault: one warning, the run kept as "needs reconnect" for the connections list,
    # and a 4xx the page answers with a reconnect instead of retrying (B11).
    ctx.log.warn(
      "arcim import-documents stopped: the provider refused the connection",
      {
        "code": reconnect_code,
        "dryRun": dry_run,
        "cursor": cursor,
        "providerStatus": error.provider_status if isinstance(error, ProviderConnectionRefusedError) else None,
        **refusal,
      },
    )
    if not dry_run:
      provider = error.provider if isinstance(error, ProviderConnectionRefusedError | ProviderCallError) else "fortnox"
      try:
        await record_document_import_needs_reconnect(ctx.settings, provider, continuation_cursor(own_run, provider, cursor), run)
      except Exception as record_error:
        ctx.log.warn("arcim import-documents run summary not stored", {"reason": str(record_error)})
    return error_response_from_code(reconnect_code, response_log, details={"reason": str(error)})

  if isinstance(error, ProviderCallError):
    # A refresh that failed for another reason answers with its own code, so the page retries a 5xx or 429 slice.
    ctx.log.warn("arcim import-documents could not refresh the connection", {"code": error.code, "cursor": cursor})
    return provider_failure_response(error, "PROVIDER_IMPORT_DOCUMENTS_FAILED")

  # Keep the provider's status, message and a body excerpt in the log, and hand the message to the page.
  provider_status = error.status_code if isinstance(error, FortnoxApiError) else None
  provider_message = fortnox_error_message(error)
  ctx.log.error(
    "arcim import-documents failed",
    error,
    {
      "providerStatus": provider_status,
      "providerMessage": provider_message,
      **refusal,
      "providerBody": (error.body or "")[:500] if isinstance(error, FortnoxApiError) else None,
    },
  )
  if isinstance(error, FortnoxDocumentScopesRequiredError):
    # Only reached while the connect request does not ask for Arkiv and Koppla fil: reconnecting cannot help, so say so.
    return error_response_from_code("PROVIDER_DOCUMENT_SCOPES_UNAVAILABLE", response_log, status=403)
  details: dict[str, Any] = {"reason": str(error)}
  if provider_status:
    details["providerStatus"] = provider_status
  if provider_message:
    details["providerMessage"] = provider_message
  return error_response_from_code("PROVIDER_IMPORT_DOCUMENTS_FAILED", response_log, details=details)
