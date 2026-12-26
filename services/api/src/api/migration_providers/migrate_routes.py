"""POST /migrate and POST /reconcile of the arcim-migration integration (port of
src/extensions/general/arcim-migration/index.ts)."""

import asyncio
from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from api.accounts.ops import attempt
from api.bookkeeping.rows import pg_value
from api.bookkeeping.sie_import_in_place import SIE_IMPORT_IN_PLACE_SQL
from api.common.db import DBContext, current_db_context, set_session_context
from api.common.errors import error_response_from_code
from api.common.js_error import UNDEFINED
from api.common.js_json import js_stringify, json_parse
from api.integrations.types import ExtensionContext
from api.invoices import bulk_reconcile_supplier_vouchers as bulk_reconcile
from api.migration_providers import complete_bokio_supplier_invoices, migration_run, provider_client
from api.migration_providers.migration_run import MigrationOptions
from api.migration_providers.provider_catalog import MIGRATION_PROVIDERS
from api.migration_providers.provider_client import ConsentNotFoundError
from api.migration_providers.provider_errors import classify_provider_error
from api.migration_providers.route_common import log_run_failure, migrate_failure_response, read_body, response_log
from api.supplier_invoices.inbox_common import BodyError, own_sessions, read_json

# ── POST /migrate ────────────────────────────────────────────────────────────────────────────────────────────────

SIE_REQUIRED_VIA_API_SV = (
  'Bokföringsdata (SIE) måste importeras först. Kryssa i "Bokföringsdata (SIE)" i guiden så att kontoplan, ingående balanser och '
  + "verifikationer hämtas innan kunder, leverantörer, fakturor och anläggningstillgångar importeras."
)
SIE_REQUIRED_VIA_API_EN = (
  'A completed SIE import is required first. Tick "Bokföringsdata (SIE)" in the wizard so the chart of accounts, opening balances and '
  + "verifications are fetched before customers, suppliers, invoices and fixed assets are imported."
)

_running: set[asyncio.Task[None]] = set()
"""The streamed runs still going: a task nothing refers to may be collected before it is done."""


async def migrate(request: Request, ctx: ExtensionContext) -> Response:
  """POST /migrate: the synchronous half of a migration (company info, the asset register, voucher reconciliation).
  Registers go through the migration job. `Accept: application/x-ndjson` streams the progress."""
  body = await read_body(request)

  def option(key: str, default: bool) -> bool:
    return default if key not in body else bool(body[key])

  consent_id = body.get("consentId")
  if not consent_id:
    return JSONResponse({"error": "consentId is required"}, status_code=400)
  if any(body.get(key) for key in ("importCustomers", "importSuppliers", "importSalesInvoices", "importSupplierInvoices")):
    return error_response_from_code("PROVIDER_REGISTERS_VIA_JOB", response_log)
  options = MigrationOptions(
    consent_id=consent_id,
    company_id=ctx.company_id,
    user_id=ctx.user_id,
    # One request per step (#2469): only the wizard's last one finishes the run. An older client that omits it gets the
    # end-of-request behaviour.
    suggest_parties=option("suggestParties", True),
    # Set once an earlier per-step request received rows on this grant: only changes how a 403 is classified.
    grant_proven=body.get("grantProven") is True,
    import_company_info=option("importCompanyInfo", True),
    # Off when omitted, so a client older than the option behaves as before.
    import_assets=option("importAssets", False),
    reconcile_vouchers=option("reconcileVouchers", True),
  )

  try:
    # Scoped to the company: the status is returned, so an unscoped read would answer for another tenant's consent id.
    consent = await provider_client.get_consent(ctx.session, consent_id, ctx.company_id)
    if consent["status"] not in (0, 1):
      return error_response_from_code("PROVIDER_CONSENT_NOT_READY", response_log, details={"consentId": consent_id, "status": consent["status"]})
    if options.import_assets and not await _has_ledger(ctx):
      return _sie_import_required(consent["provider"])

    ctx.log.info(f"Starting migration for user {ctx.user_id} from {consent['provider']}")
    if "application/x-ndjson" in (request.headers.get("accept") or ""):
      return _stream(ctx, options)
    results = await migration_run.execute_migration(ctx.session, options)
    ctx.log.info("Migration completed:", results)
    # Fully accepted now that data has been imported.
    await provider_client.accept_consent(ctx.session, consent_id)
    return JSONResponse({"success": True, "results": pg_value(results)})
  except Exception as error:
    log_run_failure(ctx.log, "arcim migration failed", error)
    return migrate_failure_response(error, consent_id)


async def _has_ledger(ctx: ExtensionContext) -> bool:
  """A completed SIE import must EXIST for the company before entity data comes in (not be part of this run). Provider
  APIs expose no general ledger, and a subledger without chart of accounts and opening balances is an incomplete
  bokföring under BFL. No provider is exempt (#2000). Company info writes no accounts or balances and is not gated;
  the asset register is, its rows carry BAS accounts and depreciation plans."""
  found = await attempt(
    ctx.session, f"SELECT count(*) AS n FROM sie_imports WHERE company_id = CAST(:c AS uuid) AND {SIE_IMPORT_IN_PLACE_SQL}", {"c": ctx.company_id}
  )
  return bool(found.first and found.first["n"] >= 1)


def _sie_import_required(provider: str) -> Response:
  # A provider that serves SIE over the API has no file to upload: point at the wizard's checkbox instead.
  via_api = any(p["id"] == provider and p["sieViaApi"] for p in MIGRATION_PROVIDERS)
  return error_response_from_code(
    "PROVIDER_SIE_IMPORT_REQUIRED",
    response_log,
    details={"provider": provider},
    message_sv=SIE_REQUIRED_VIA_API_SV if via_api else None,
    message_en=SIE_REQUIRED_VIA_API_EN if via_api else None,
  )


def _stream(ctx: ExtensionContext, options: MigrationOptions) -> Response:
  """One NDJSON line per progress event, then a terminal `done` or `error` line. An error after the stream opened cannot
  change the HTTP status, so the `error` line carries the envelope the JSON path answers with.

  The run is a task of its own in a session of its own: a reader that goes away (tab closed, navigation) ends the
  narration, never the migration."""
  events: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
  sessions = own_sessions(ctx.session)
  db_context = current_db_context(ctx.session) or DBContext()

  async def run() -> None:
    try:
      async with sessions() as session:
        await set_session_context(session, db_context)
        try:
          results = await migration_run.execute_migration(session, options, on_progress=lambda p: events.put_nowait({"kind": "progress", **p}))
          ctx.log.info("Migration completed:", results)
          await provider_client.accept_consent(session, options.consent_id)
        except Exception:
          # What the finished steps wrote stays, as each of Accounted's own writes did.
          await session.commit()
          raise
        await session.commit()
      events.put_nowait({"kind": "done", "success": True, "results": pg_value(results)})
    except Exception as error:
      log_run_failure(ctx.log, "arcim migration failed", error)
      events.put_nowait({"kind": "error", **json_parse(bytes(migrate_failure_response(error, options.consent_id).body).decode())})
    finally:
      events.put_nowait(None)

  task = asyncio.create_task(run())
  _running.add(task)
  task.add_done_callback(_running.discard)

  async def lines() -> AsyncIterator[bytes]:
    while (event := await events.get()) is not None:
      yield (js_stringify(event) + "\n").encode()

  return StreamingResponse(lines(), headers={"Content-Type": "application/x-ndjson; charset=utf-8", "Cache-Control": "no-store", "X-Accel-Buffering": "no"})


# ── POST /reconcile ──────────────────────────────────────────────────────────────────────────────────────────────


def _provider_error_code(error: Exception) -> str:
  """A consent that vanished or lost its tokens between the check and the pass carries status 404; the provider-side
  failures have their own classes."""
  if isinstance(error, ConsentNotFoundError) or getattr(error, "status", None) == 404:
    return "PROVIDER_CONSENT_NOT_FOUND"
  return classify_provider_error(error) or "PROVIDER_MIGRATE_FAILED"


async def _keep_finished_writes(session: AsyncSession) -> None:
  """After a failed pass: what it wrote stays, as each of Accounted's own writes did, unless the database refused a
  statement. Then its transaction is lost, and the session is made usable again."""
  try:
    # A lost transaction refuses this; its COMMIT would answer without an error and save nothing.
    await session.execute(text("SELECT 1"))
    await session.commit()
  except SQLAlchemyError:
    await session.rollback()


async def reconcile(request: Request, ctx: ExtensionContext) -> Response:
  """POST /reconcile: link settled supplier invoices to the payment verifikat the SIE import brought in, again at any time.
  The migration does it as its last step, but the ledger may land after the registers. `{dryRun: true}` previews.

  With `consentId` it also asks the provider: `paymentRefresh` brings the payment state of migrated supplier invoices
  still open here up to date, and `registrationLinks` links the verifikat that booked each invoice. The consent is
  checked before anything is written, so a wrong id is a clean 404; a provider failure inside either pass is reported
  beside the results already persisted."""
  try:
    raw = await read_json(request)
  except BodyError:
    raw = None
  # An empty body is a real run.
  body = raw if isinstance(raw, dict) else {}
  if not isinstance(body.get("completeBokioSupplierInvoices", False), bool):
    return JSONResponse({"error": "completeBokioSupplierInvoices måste vara ett booleskt värde"}, status_code=400)
  complete_bokio = body.get("completeBokioSupplierInvoices") is True
  dry_run = body.get("dryRun", UNDEFINED) is not False if complete_bokio else body.get("dryRun") is True
  consent_id = body["consentId"] if isinstance(body.get("consentId"), str) and body["consentId"] else None

  if consent_id:
    try:
      consent = await provider_client.get_consent(ctx.session, consent_id, ctx.company_id)
    except Exception as error:
      ctx.log.error("arcim reconcile: consent lookup failed", error)  # noqa: TRY400 (the TS log line)
      return migrate_failure_response(error, consent_id)
    if complete_bokio and consent["provider"] != "bokio":
      return JSONResponse({"error": "Välj en Bokio-anslutning för att komplettera leverantörsfakturor."}, status_code=400)

  if complete_bokio:
    if not consent_id:
      return JSONResponse({"error": "Anslutningens consentId krävs."}, status_code=400)
    try:
      completion = await complete_bokio_supplier_invoices.complete_bokio_supplier_invoices(
        ctx.session, company_id=ctx.company_id, consent_id=consent_id, dry_run=dry_run, start=not dry_run
      )
      return JSONResponse({"success": True, "dryRun": dry_run, "supplierCompletion": pg_value(completion)})
    except Exception as error:
      ctx.log.error("Bokio supplier completion failed", error)  # noqa: TRY400 (the TS log line)
      return migrate_failure_response(error, consent_id)

  try:
    result = await bulk_reconcile.reconcile_supplier_invoice_vouchers(ctx.session, company_id=ctx.company_id, user_id=ctx.user_id, dry_run=dry_run)
    if not dry_run:
      await ctx.session.commit()
    _log_counts(ctx, "arcim reconcile completed", dry_run, result, ("autoLinked", "ambiguous", "unmatched"))
  except Exception as error:
    ctx.log.error("arcim reconcile failed", error)  # noqa: TRY400 (the TS log line)
    return error_response_from_code("PROVIDER_MIGRATE_FAILED", response_log, details={"reason": str(error)})
  answer: dict[str, Any] = {"success": True, "dryRun": dry_run, "result": result}
  if not consent_id:
    return JSONResponse(pg_value(answer))

  # Before the relink, which makes open rows ineligible for a later refresh.
  payment_refresh, refresh_error = None, None
  try:
    payment_refresh = await migration_run.refresh_migrated_supplier_payment_state(
      ctx.session,
      company_id=ctx.company_id,
      consent_id=consent_id,
      dry_run=dry_run,
      # A dry run leaves these rows untouched, but the real payment pass makes them ineligible for a refresh.
      exclude_invoice_ids=[link["supplier_invoice_id"] for link in result["links"]],
    )
    if not dry_run:
      await ctx.session.commit()
    _log_counts(
      ctx, "arcim supplier payment-state refresh completed", dry_run, payment_refresh, ("providerInvoices", "matched", "updated", "unchanged", "unmatched")
    )
  except Exception as error:
    ctx.log.error("arcim supplier payment-state refresh failed", error)  # noqa: TRY400 (the TS log line)
    refresh_error = {"code": _provider_error_code(error)}
    await _keep_finished_writes(ctx.session)

  # A failed refresh defers the linking, or its rows could never be refreshed.
  registration_links, links_error = None, refresh_error
  if refresh_error is None:
    try:
      registration_links = await migration_run.relink_registration_vouchers(ctx.session, company_id=ctx.company_id, consent_id=consent_id, dry_run=dry_run)
      if not dry_run:
        await ctx.session.commit()
      counted = ("providerInvoices", "matched", "linked", "refNotFetched", "ambiguous", "amountMismatch")
      _log_counts(ctx, "arcim registration relink completed", dry_run, registration_links, counted)
    except Exception as error:
      ctx.log.error("arcim registration relink failed", error)  # noqa: TRY400 (the TS log line)
      links_error = {"code": _provider_error_code(error)}
      await _keep_finished_writes(ctx.session)

  answer["registrationLinks"] = registration_links
  if links_error:
    answer["registrationLinksError"] = links_error
  answer["paymentRefresh"] = payment_refresh
  if refresh_error:
    answer["paymentRefreshError"] = refresh_error
  return JSONResponse(pg_value(answer))


def _log_counts(ctx: ExtensionContext, message: str, dry_run: bool, counts: dict[str, Any], keys: tuple[str, ...]) -> None:
  ctx.log.info(message, {"companyId": ctx.company_id, "dryRun": dry_run, **{key: counts.get(key) for key in keys}})
