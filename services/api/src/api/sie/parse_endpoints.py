"""POST /import/sie/parse (port of src/app/api/import/sie/parse/route.ts, import_export.api.01): read an SIE file and
preview what importing it would do. Nothing is written."""

import re
from typing import Any
from uuid import UUID

from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from api.accounts.bas_data import BAS_REFERENCE
from api.accounts.ops import attempt
from api.bookkeeping.rows import pg_value
from api.common.error_messages import get_error_message
from api.common.errors import error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.companies.org_number import check_source_org_number
from api.logging import Logger
from api.sie import service
from api.sie.account_mapper import get_mapping_stats
from api.sie.artifact_scan import format_sie_artifact_warning, scan_sie_for_cp1252_artifacts
from api.sie.chart_plan import plan_chart_changes
from api.sie.endpoints import router
from api.sie.file_extensions import has_sie_file_extension
from api.sie.fiscal_year import resolve_sie_fiscal_year
from api.sie.import_endpoints import sie_job_validation_response
from api.sie.import_jobs import SIEJobValidationError
from api.sie.import_lookup import calculate_file_hash, check_duplicate_import, check_duplicate_period_import
from api.sie.intake import read_sie_request_file
from api.sie.job_contract import FILE_BYTES
from api.sie.shared.register_parse_route import size_mb
from api.sie.voucher_only import is_voucher_only_sie


async def _chart_numbers(session: AsyncSession, company_id: UUID) -> set[str]:
  chart = await attempt(session, "SELECT account_number FROM chart_of_accounts WHERE company_id = :c", {"c": company_id})
  if chart.error is not None:
    raise chart.error
  return {row["account_number"] for row in chart.rows}


def _warn_of_artifacts(parsed: dict[str, Any], content: str, encoding: str, log: Logger) -> None:
  """Text decoded wrongly before it reached us becomes a warning on the preview, so the user can stop before importing."""
  scan = scan_sie_for_cp1252_artifacts(parsed)
  if not scan.flagged:
    return
  line = next((i for i, text in enumerate(re.split(r"\r?\n", content), 1) if scan.samples[0] in text), 1)
  parsed["issues"].append({"severity": "warning", "line": line, "message": format_sie_artifact_warning(scan)})
  log.warning("sie parse: CP1252 mojibake artifacts in decoded content", encoding=encoding, artifactCount=scan.artifact_count, samples=scan.samples)


async def _preview(ctx: RouteContext, parsed: dict[str, Any], suggested: dict[str, Any], replaces_import_id: str | None) -> dict[str, Any]:
  session, company_id = ctx.session, ctx.company_id
  mappings, unused = suggested["mappings"], suggested["unusedAccounts"]
  preview = service.generate_import_preview(parsed, mappings)
  for key in ("excludedSystemAccounts", "archivedOnlyAccounts", "unusedAccounts", "unusedOwnAccounts"):
    preview[key] = suggested[key]
  preview["accountCount"] = len(parsed["accounts"]) - len(suggested["excludedSystemAccounts"])

  # The mapping counts score the file against the BAS reference; this says what happens to this company's chart, also
  # with "only the accounts the file uses" switched on (#63).
  chart = await _chart_numbers(session, company_id)
  preview["chart"] = plan_chart_changes(mappings, chart)
  if unused:
    numbers = {account["number"] for account in unused}
    preview["chartUsedOnly"] = plan_chart_changes([m for m in mappings if m["sourceAccount"] not in numbers], chart)

  # Another organisation's file: the review step asks for the confirmation the submission requires.
  org = await check_source_org_number(session, company_id, parsed["header"].get("orgNumber"))
  preview["orgNumberMismatch"], preview["companyOrgNumber"] = org.mismatch, org.company_org_number

  # The verdict the import itself runs, here instead of after the mapping step.
  start, end = parsed["stats"].get("fiscalYearStart"), parsed["stats"].get("fiscalYearEnd")
  if start and end:
    preview["fiscalYear"] = await service.precheck_fiscal_period(session, company_id, start, end)

  # What the year will open on in the books against the file's #IB (crm#1099).
  continuity = await service.diagnose_opening_balance_continuity(session, company_id, parsed, mappings, replaces_import_id=replaces_import_id)
  if continuity:
    preview["openingBalanceContinuity"] = continuity
  return preview


@router.post("/import/sie/parse", summary="Preview an SIE file", response_model=None)
@with_route_context("sie_import.parse")
async def parse_sie_upload(request: Request, ctx: RouteContext) -> Response:
  """multipart/form-data: `file`, or `storagePath` + `filename` for one uploaded straight to storage."""
  session, company_id, request_id = ctx.session, ctx.company_id, ctx.request_id
  file = await read_sie_request_file(await request.form(), company_id)
  if file is None:
    return error_response_from_code("SIE_PARSE_NO_FILE", ctx.log, request_id=request_id)
  if not has_sie_file_extension(file.name):
    return error_response_from_code("SIE_PARSE_INVALID_TYPE", ctx.log, request_id=request_id, details={"filename": file.name})
  if len(file.content) > FILE_BYTES:
    return error_response_from_code("SIE_PARSE_FILE_TOO_LARGE", ctx.log, request_id=request_id, details={"sizeMb": size_mb(len(file.content))})
  if not file.content:
    return error_response_from_code("SIE_PARSE_EMPTY", ctx.log, request_id=request_id)

  log = ctx.log.bind(filename=file.name, sizeBytes=len(file.content))
  try:
    encoding = service.detect_sie_encoding(file.content)
    content = service.decode_sie_file(file.content)
    duplicate = await check_duplicate_import(session, company_id, content)
    parsed = service.parse_sie_file(content)
    await resolve_sie_fiscal_year(session, company_id, parsed)
    _warn_of_artifacts(parsed, content, encoding, log)

    start, end = parsed["stats"].get("fiscalYearStart"), parsed["stats"].get("fiscalYearEnd")
    period_duplicate = await check_duplicate_period_import(session, company_id, start, end) if start and end else None

    validation = service.validate_sie_file(parsed)
    found = {"errors": validation["errors"], "warnings": validation["warnings"]}
    if not validation["valid"]:
      log.warning("sie parse: the file failed validation", errorCount=len(found["errors"]), errors=found["errors"][:5])
      return error_response_from_code("SIE_PARSE_VALIDATION_FAILED", log, request_id=request_id, details=found)

    suggested = service.suggest_sie_mappings(parsed, list(BAS_REFERENCE), await service.load_mappings(session, company_id))
    preview = await _preview(ctx, parsed, suggested, period_duplicate["id"] if period_duplicate else None)
    answer = {
      "success": True,
      "existingImport": duplicate or period_duplicate,
      # Replacing an imported year with a verifikat-only file would drop every verifikat it does not carry (crm#1049).
      "appendOnly": period_duplicate is not None and is_voucher_only_sie(parsed),
      "encoding": encoding,
      "fileHash": calculate_file_hash(content),
      "parsed": {key: parsed[key] for key in ("header", "accounts", "stats", "issues")},
      "mappings": suggested["mappings"],
      "mappingStats": get_mapping_stats(suggested["mappings"]),
      "preview": preview,
      "validation": {"valid": True, **found},
    }
    return JSONResponse(pg_value(answer))
  except SIEJobValidationError as error:
    # The file is readable and the import's own rule refused it: its sentence says what to do.
    return sie_job_validation_response(error, log, request_id)
  except Exception as error:
    log.exception("sie parse failed")
    return error_response_from_code("SIE_PARSE_FAILED", log, request_id=request_id, details={"reason": get_error_message(error)})
