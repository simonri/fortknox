"""The bookkeeping half of the migration wizard: GET /preview, GET /sie-data and POST /import-sie of the
arcim-migration integration (port of src/extensions/general/arcim-migration/index.ts).

A fetched year never crosses a response or request body: /sie-data archives each file in the company's intake and
answers with its path, and /import-sie reads it back by that path, only for the active company.
"""

import math
from typing import Any
from uuid import UUID

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from api.accounts.ops import attempt
from api.bookkeeping.rows import pg_value
from api.bookkeeping.sie_import_in_place import SIE_IMPORT_IN_PLACE_SQL
from api.common.errors import error_response, error_response_from_code
from api.common.js_error import UNDEFINED, truthy
from api.common.js_json import js_to_number
from api.common.structured_errors import get_error_entry
from api.common.user_facing import user_facing_code
from api.integrations.types import ExtensionContext
from api.migration_providers import import_assets, provider_client, sie_fetcher
from api.migration_providers.entity_mapper import map_company_info
from api.migration_providers.fortnox_vat_codes import fortnox_vat_code_to_treatment
from api.migration_providers.mapping_targets import build_mapping_targets
from api.migration_providers.provider_catalog import provider_supports_sie
from api.migration_providers.provider_client import ConsentNotFoundError, ResolvedConsent
from api.migration_providers.provider_errors import subscription_refusal
from api.migration_providers.route_common import log_run_failure, module_log, provider_failure_response, response_log
from api.migration_providers.sie_fetcher import MAX_SELECTED_FISCAL_YEARS, FiscalYearSelectionError
from api.sie import intake
from api.sie import service as sie_service
from api.sie.account_mapper import get_mapping_stats
from api.sie.artifact_scan import format_sie_artifact_warning, scan_sie_for_cp1252_artifacts
from api.sie.import_endpoints import sie_job_validation_response
from api.sie.import_jobs import SIEIntakeNotFoundError, SIEIntakePathError, SIEJobDatabaseError, SIEJobValidationError
from api.sie.import_lookup import find_overlapping_period_imports
from api.sie.theater_model import build_theater_model
from api.supplier_invoices.inbox_common import BodyError, read_json

# ── GET /preview ─────────────────────────────────────────────────────────────────────────────────────────────────


async def preview(request: Request, ctx: ExtensionContext) -> Response:
  """GET /preview: the connected company, what its ledger holds and the fiscal years the source has, before anything is
  imported."""
  consent_id = request.query_params.get("consentId")
  if not consent_id:
    return error_response_from_code("VALIDATION_ERROR", response_log, details={"field": "consentId", "reason": "required"})
  try:
    # Scoped to the company: the status is returned, so an unscoped read would answer for another tenant's consent id.
    consent = await provider_client.get_consent(ctx.session, consent_id, ctx.company_id)
    if consent["status"] not in (0, 1):
      return error_response_from_code("PROVIDER_CONSENT_NOT_READY", response_log, details={"consentId": consent_id, "status": consent["status"]})
    resolved = await provider_client.resolve_consent(ctx.session, ctx.company_id, consent_id)
    company_info = await _company_info(ctx, resolved)
    sie = await _preview_sie(ctx, resolved, consent_id, grant_proven=company_info is not None)
    asset_stats = await _asset_stats(ctx, resolved)
    imports = await attempt(
      ctx.session, f"SELECT fiscal_year_start FROM sie_imports WHERE company_id = CAST(:c AS uuid) AND {SIE_IMPORT_IN_PLACE_SQL}", {"c": ctx.company_id}
    )
    return JSONResponse(
      {
        "consent": {"id": consent["id"], "provider": consent["provider"], "status": consent["status"], "companyName": consent["companyName"]},
        "companyInfo": company_info,
        **sie,
        # The picker enforces /sie-data's own cap, read from here.
        "maxSelectedYears": MAX_SELECTED_FISCAL_YEARS,
        # Oldest first: the picker skips them when the source has more years than one run takes.
        "importedFiscalYears": sorted({row["fiscal_year_start"].year for row in imports.rows if row["fiscal_year_start"]}),
        "assetStats": asset_stats,
        "hasSieData": bool(imports.rows),
      }
    )
  except Exception as error:
    log_run_failure(ctx.log, "arcim preview failed", error)
    if isinstance(error, ConsentNotFoundError):
      return error_response_from_code("PROVIDER_CONSENT_NOT_FOUND", response_log, details={"consentId": consent_id})
    return provider_failure_response(error, "PROVIDER_PREVIEW_FAILED")


async def _company_info(ctx: ExtensionContext, resolved: ResolvedConsent) -> dict[str, Any] | None:
  """The provider's company card. A missing licence or an inactive API module dooms every later call too, so it fails the
  preview with its typed code; any other failure leaves the card out, since the preview is useful without it."""
  try:
    info = await provider_client.fetch_company_info_direct(resolved["consent"]["provider"], resolved["accessToken"], resolved.get("providerCompanyId"))
    return map_company_info(info) if info else None
  except Exception as error:
    if subscription_refusal(error):
      raise
    ctx.log.info("Company info fetch failed:", str(error))
    return None


async def _preview_sie(ctx: ExtensionContext, resolved: ResolvedConsent, consent_id: str, *, grant_proven: bool) -> dict[str, Any]:
  """`{sieAvailable, sieStats, sieError, sourceYears}`. The counts cover the default years whose export came back and name
  them (`fiscalYears`), because a mid-year export has few vouchers in the newest year alone. `sieError` says why a fetch
  failed; it stays None for a provider that serves no SIE. A company card that came back proves the token answers, so a
  403 on the year list is the provider closing the ledger, not a dead grant."""
  answer: dict[str, Any] = {"sieAvailable": False, "sieStats": None, "sieError": None, "sourceYears": []}
  provider = resolved["consent"]["provider"]
  if not provider_supports_sie(provider):
    return answer
  try:
    ctx.log.info(f"Fetching SIE export from {provider} for consent {consent_id}...")
    fetched = await sie_fetcher.fetch_provider_sie_files(provider, resolved["accessToken"], resolved.get("providerCompanyId"))
    answer["sourceYears"] = fetched["sourceYears"]
    files, failed = fetched["files"], fetched["failedYears"]
    if files:
      merged = sie_service.merge_parsed_sie_files([sie_service.parse_sie_file(f["rawContent"]) for f in files])
      answer["sieAvailable"] = True
      answer["sieStats"] = {
        "accountCount": len(merged["accounts"]),
        "transactionCount": len(merged["vouchers"]),
        "fiscalYears": [f["fiscalYear"] for f in files],
      }
    elif failed:
      # The year list came back but no year's export did: the first failed year says why.
      answer["sieError"] = {key: failed[0][key] for key in ("code", "reason") if failed[0].get(key) is not None}
      ctx.log.info(f"SIE export failed ({failed[0]['code']}):", "; ".join(f"{f['year']}: {f['error']}" for f in failed))
  except Exception as error:
    answer["sieError"] = sie_fetcher.classify_sie_fetch_failure(error, grant_proven=grant_proven)
    ctx.log.info(f"SIE export failed ({answer['sieError']['code']}):", str(error))
  return answer


async def _asset_stats(ctx: ExtensionContext, resolved: ResolvedConsent) -> dict[str, int] | None:
  """The Fortnox asset register's size; a consent without the scope, or a failed read, leaves the line out."""
  if resolved["consent"]["provider"] != "fortnox":
    return None
  try:
    return await import_assets.fetch_fortnox_asset_preview(resolved["accessToken"])
  except Exception as error:
    ctx.log.info("Asset preview failed:", str(error))
    return None


# ── GET /sie-data ────────────────────────────────────────────────────────────────────────────────────────────────


def _requested_years(raw: str) -> list[int] | None:
  """`years=2024,2025`: the start years the user ticked, oldest first, or None when the list is not one."""
  numbers = [js_to_number(part) for part in raw.split(",") if part]
  if not numbers or not all(math.isfinite(n) and n == int(n) and 1900 <= n <= 2200 for n in numbers):
    return None
  return sorted({int(n) for n in numbers})


async def sie_data(request: Request, ctx: ExtensionContext) -> Response:
  """GET /sie-data: fetch and parse the selected fiscal years for the mapping step. Every selected year is one export
  fetched in this request, so the selection is the user's own wait."""
  consent_id = request.query_params.get("consentId")
  if not consent_id:
    return JSONResponse({"error": "consentId is required"}, status_code=400)

  years: list[int] | None = None
  years_param = request.query_params.get("years")
  if years_param is not None:
    years = _requested_years(years_param)
    if years is None:
      return error_response_from_code("VALIDATION_ERROR", response_log, details={"field": "years", "reason": "comma-separated fiscal year start years"})
    if len(years) > MAX_SELECTED_FISCAL_YEARS:
      return error_response_from_code(
        "VALIDATION_ERROR",
        response_log,
        message_sv=f"Högst {MAX_SELECTED_FISCAL_YEARS} räkenskapsår kan hämtas per körning. Välj färre år; resten kan hämtas i en ny körning, äldst först.",
        message_en=f"At most {MAX_SELECTED_FISCAL_YEARS} fiscal years can be fetched per run. "
        + "Select fewer years; fetch the rest in a second run, oldest first.",
        details={"field": "years", "reason": "too_many", "max": MAX_SELECTED_FISCAL_YEARS, "requested": len(years)},
      )

  try:
    return await _sie_data(ctx, consent_id, years)
  except FiscalYearSelectionError as error:
    unknown = ", ".join(map(str, error.unknown_years))
    return error_response_from_code(
      "VALIDATION_ERROR",
      response_log,
      message_sv=f"Räkenskapsår {unknown} finns inte hos leverantören.",
      message_en=f"Fiscal years {unknown} do not exist at the provider.",
      details={"field": "years", "reason": "unknown_year", "unknownYears": error.unknown_years},
    )
  except SIEJobValidationError as error:
    # A file the archive refuses (over 50 MB) names itself.
    return sie_job_validation_response(error, response_log, ctx.request_id)
  except Exception as error:
    ctx.log.error("arcim sie-data fetch failed", error)  # noqa: TRY400 (the TS log line)
    # Fetched fine, but storage would not keep a file: never "could not fetch from the provider".
    if isinstance(error, intake.SIEArchiveUnavailableError):
      return error_response_from_code("SIE_INTAKE_ARCHIVE_UNAVAILABLE", response_log, request_id=ctx.request_id)
    return provider_failure_response(error, "PROVIDER_SIE_FETCH_FAILED")


async def _sie_data(ctx: ExtensionContext, consent_id: str, years: list[int] | None) -> Response:
  resolved = await provider_client.resolve_consent(ctx.session, ctx.company_id, consent_id)
  provider, access_token = resolved["consent"]["provider"], resolved["accessToken"]
  if not provider_supports_sie(provider):
    return error_response_from_code("PROVIDER_SIE_NOT_SUPPORTED", response_log, details={"provider": provider})

  fetched = await sie_fetcher.fetch_provider_sie_files(provider, access_token, resolved.get("providerCompanyId"), years=years)
  files, failed_years = fetched["files"], fetched["failedYears"]
  if not files:
    # Name the selection: the explicit years when the picker sent them, else the rolling default window.
    default = sie_fetcher.get_allowed_fiscal_years()
    selection = ", ".join(map(str, years)) if years else f"{min(default)}-{max(default)}"
    return error_response_from_code(
      "PROVIDER_SIE_NO_YEARS",
      response_log,
      message_sv=f"Inga räkenskapsår {selection} hittades hos leverantören.",
      message_en=f"No fiscal years available for {selection}.",
      details={"failedYears": failed_years} if failed_years else UNDEFINED,
    )

  # Every file is parsed once. Only the newest is validated: the validator assumes one file's own current year, which the
  # merged view does not keep, and an older year's problems surface per file at import.
  parsed = [sie_service.parse_sie_file(f["rawContent"]) for f in files]
  validation = sie_service.validate_sie_file(parsed[-1])
  if not validation["valid"]:
    errors = validation["errors"]
    ctx.log.warn(f"arcim sie-data validation failed for {provider} fiscal year {files[-1]['fiscalYear']}: {len(errors)} error(s): {' | '.join(errors[:3])}")
    return JSONResponse({"error": "validation", "message": "SIE file validation failed", "validation": validation}, status_code=400)

  # The preview and the theater read every fiscal year: a mid-year export has few or no vouchers in the newest file.
  merged = sie_service.merge_parsed_sie_files(parsed)
  accounts = [{"number": a["number"], "name": a["name"]} for a in sie_service.sie_accounts_offered_for_mapping(merged["accounts"], parsed)]
  company_id = UUID(ctx.company_id)
  stored = await sie_service.load_mappings(ctx.session, company_id)
  targets = await build_mapping_targets(ctx.session, ctx.company_id, module_log)
  # The decision the file upload makes, over the whole dataset (#3312): a class 9 account with amounts goes to 2999, where
  # a stored 9xxx mapping would hand the job a target it refuses.
  decided = sie_service.suggest_sie_mappings(merged, [dict(t) for t in targets], stored, accounts)
  mappings = await _with_source_vat_codes(ctx, provider, access_token, decided["mappings"])
  mapping_stats = get_mapping_stats(mappings)
  ctx.log.info(f"Account mapping: {len(accounts)} unique accounts across {len(files)} files, {mapping_stats['unmapped']} unmapped")

  preview = sie_service.generate_import_preview(merged, mappings)
  # Named as the upload's preview names them: definitions no chart can hold, and the unused BAS definitions the "only the
  # accounts the files use" switch leaves out (#63).
  preview["archivedOnlyAccounts"] = decided["archivedOnlyAccounts"]
  preview["unusedAccounts"] = decided["unusedAccounts"]

  archived = [await intake.archive_sie_intake_text(ctx.company_id, f["rawContent"]) for f in files]
  statuses = [await _file_status(ctx, file, year, kept) for file, year, kept in zip(files, parsed, archived, strict=True)]
  replaced = sum(1 for status in statuses if status["previousImport"])
  return JSONResponse(
    {
      # Built here: the whole parse is as large as the files and stays on the server with them.
      "accounts": merged["accounts"],
      "theater": build_theater_model(merged),
      "mappings": mappings,
      "mappingStats": mapping_stats,
      "preview": pg_value(preview),
      "validation": validation,
      "fileStatuses": statuses,
      "allImported": False,
      "newFileCount": len(statuses) - replaced,
      "replacedFileCount": replaced,
      # The wizard warns about these before it goes on, so an IB/UB gap cannot slip through.
      "failedYears": failed_years,
      "omittedYears": fetched["omittedYears"],
      "basAccounts": targets,
    }
  )


async def _with_source_vat_codes(ctx: ExtensionContext, provider: str, access_token: str, mappings: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """The momskod each account has in the source system, which SIE's #KONTO does not carry (#2585). Optional: a failed
  chart fetch is logged and the step falls back to the label suggestion."""
  try:
    chart = await provider_client.fetch_accounting_accounts_direct(provider, access_token)
    codes = {account["accountNumber"]: account["vatCode"] for account in chart if account.get("vatCode")}
    if not codes:
      return mappings
    mappings = sie_service.apply_source_vat_codes(mappings, codes, fortnox_vat_code_to_treatment)
    translated = sum(1 for m in mappings if m.get("providerVatTreatment"))
    ctx.log.info(f"Account mapping: {len(codes)} {provider} VAT codes fetched, {translated} translated to a treatment")
  except Exception as error:
    ctx.log.warn(f"Account mapping: {provider} chart fetch failed, VAT codes fall back to label suggestions", error)
  return mappings


async def _file_status(ctx: ExtensionContext, file: dict[str, Any], parsed: Any, archived: intake.ArchivedSIEText) -> dict[str, Any]:
  """One fetched year: the path /import-sie reads it from and the import it would replace. Earlier imports are found by
  fiscal period, never by file hash: a provider stamps every export with its #GEN date. Newest first, so the wizard does
  not show a stale one (issue #1667)."""
  stats = parsed["stats"]
  previous = None
  if stats["fiscalYearStart"] and stats["fiscalYearEnd"]:
    overlapping = await find_overlapping_period_imports(ctx.session, ctx.company_id, str(stats["fiscalYearStart"]), str(stats["fiscalYearEnd"]))
    if overlapping:
      newest = overlapping[0]
      previous = {
        "id": newest["id"],
        "importedAt": newest["imported_at"],
        "fiscalYearStart": newest["fiscal_year_start"],
        "fiscalYearEnd": newest["fiscal_year_end"],
      }
  return {
    "fiscalYear": file["fiscalYear"],
    "storagePath": archived.path,
    "filename": f"migration-sie-{file['fiscalYear']}.se",
    "bytes": archived.bytes,
    "voucherCount": stats["totalVouchers"],
    "previousImport": previous,
    # Older wizard builds read this pair instead.
    "alreadyImported": previous is not None,
    "importedAt": previous["importedAt"] if previous else None,
  }


# ── POST /import-sie ─────────────────────────────────────────────────────────────────────────────────────────────


async def import_sie(request: Request, ctx: ExtensionContext) -> Response:
  """POST /import-sie: submit one archived year as an SIE import job. Answers 202: the ledger work is the job's."""
  try:
    raw = await read_json(request)
  except BodyError:
    raw = None
  body = raw if isinstance(raw, dict) else {}
  storage_path, filename, mappings, options = body.get("storagePath"), body.get("filename", "migration.se"), body.get("mappings"), body.get("options")
  if not isinstance(storage_path, str) or not storage_path or not isinstance(filename, str) or not isinstance(mappings, list) or not truthy(options):
    return error_response_from_code(
      "VALIDATION_ERROR", response_log, request_id=ctx.request_id, details={"fields": ["storagePath", "mappings", "options"], "reason": "required"}
    )
  # Another truthy value than an object is accepted and names no option.
  options = options if isinstance(options, dict) else {}

  # Only the active company's own intake is read: another company's path, a traversal or a made-up key is refused before
  # storage is asked.
  try:
    original = await intake.read_sie_intake_file(ctx.company_id, storage_path, filename)
  except SIEIntakePathError:
    return error_response_from_code(
      "FORBIDDEN",
      response_log,
      request_id=ctx.request_id,
      message_sv="SIE-filen hör inte till det här företaget.",
      message_en="The SIE file does not belong to this company.",
      details={"field": "storagePath"},
    )
  except SIEIntakeNotFoundError:
    return error_response_from_code(
      "NOT_FOUND",
      response_log,
      request_id=ctx.request_id,
      message_sv="SIE-filen hittades inte. Hämta bokföringsdatan från leverantören igen.",
      message_en="The SIE file was not found. Fetch the accounting data from the provider again.",
      details={"field": "storagePath"},
    )
  except SIEJobValidationError as error:
    return sie_job_validation_response(error, response_log, ctx.request_id)

  try:
    # Blob.text(): UTF-8 without its byte order mark, whatever does not decode replaced.
    content = original.content.decode("utf-8", errors="replace").removeprefix("\ufeff")
    parsed = sie_service.parse_sie_file(content)

    # Mojibake tripwire: warn, never block. The archived file holds already-decoded text, so an upstream that read CP437
    # as windows-1252 has baked the corruption in before we see it.
    scan = scan_sie_for_cp1252_artifacts(parsed)
    if scan.flagged:
      ctx.log.warn("import-sie: CP1252 mojibake artifacts in SIE text", {"artifactCount": scan.artifact_count, "samples": scan.samples})

    unmapped = [m for m in mappings if not m.get("targetAccount")]
    if unmapped:
      return error_response_from_code(
        "SIE_IMPORT_UNMAPPED_ACCOUNTS",
        response_log,
        request_id=ctx.request_id,
        details={"unmappedAccounts": [{"account": m.get("sourceAccount"), "name": m.get("sourceName")} for m in unmapped]},
      )

    update_names = options.get("updateAccountNames")
    job = await sie_service.submit_sie_job(
      ctx.session,
      UUID(ctx.company_id),
      UUID(ctx.user_id),
      content,
      mappings,
      {
        "filename": f"migration-sie-{parsed['stats']['fiscalYearStart']}.se",
        **options,
        "updateAccountNames": True if update_names is None else update_names,
        "onExistingPeriod": "replace" if options.get("supersedesImportId") else "block",
      },
      original,
      "provider_migration",
      {"source": "migration", "via": "provider_migration", "fetchedBy": {"type": "user", "user_id": ctx.user_id, "label": "provider-migration"}},
    )
    sie_service.run_sie_worker_after_commit(job["id"])
    return JSONResponse(
      {
        "importId": str(job["id"]),
        "state": job["job_state"],
        "warnings": [format_sie_artifact_warning(scan)] if scan.flagged else [],
        "statusUrl": f"/api/import/sie/{job['id']}",
      },
      status_code=202,
    )
  except SIEJobValidationError as error:
    # The validator's sentence names the voucher or account that refused the file.
    return sie_job_validation_response(error, response_log, ctx.request_id)
  except Exception as error:
    # A job RPC that refused rolled back, so nothing started: answer the code the manual upload gives it. A sentence
    # written for the reader is the answer here as on the upload door. SIE_IMPORT_UNEXPECTED ("could not be confirmed") is
    # for an outcome that really is unknown.
    if (isinstance(error, SIEJobDatabaseError) and error.code and get_error_entry(error.code)) or user_facing_code(error):
      return error_response(error, response_log, request_id=ctx.request_id)
    ctx.log.error("arcim sie import failed", error)  # noqa: TRY400 (the TS log line)
    return provider_failure_response(error, "SIE_IMPORT_UNEXPECTED")
