"""The declaration files the dashboard and the v1 API both hand out (src/lib/reports/filing-report-service.ts). buildSruZip and
getPeriodiskSammanstallningCsv are ported ahead by reports.api.01, getVatEskdFile by reports.api.02; the rest comes with
reports.api.04."""

import io
import zipfile
from collections.abc import Mapping
from typing import Any

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.error_messages import UNDEFINED, get_error_message
from api.common.invariants.org_number import org_number_key
from api.companies.org_number import read_company_org_number
from api.reports import periodisk_sammanstallning, vat_declaration
from api.reports.periodisk_sammanstallning_csv import PsCsvBuildError, build_periodisk_sammanstallning_csv
from api.reports.repository import ReportRepository
from api.reports.vat_eskd_file import build_eskd_file


def build_sru_zip(submission: Mapping[str, str]) -> bytes:
  """buildSruZip: the two SRU files Skatteverket takes ({infoSru, blanketterSru}), in ISO 8859-1 (UTF-8 mojibakes å/ä/ö and is
  rejected at upload), zipped."""
  packed = io.BytesIO()
  with zipfile.ZipFile(packed, "w") as archive:
    archive.writestr("INFO.SRU", submission["infoSru"].encode("latin-1", "replace"))
    archive.writestr("BLANKETTER.SRU", submission["blanketterSru"].encode("latin-1", "replace"))
  return packed.getvalue()


async def get_periodisk_sammanstallning_csv(ctx: OperationContext, params: Mapping[str, Any]) -> OperationOutcome:
  """getPeriodiskSammanstallningCsv: the SKV 574008 file of {period_type, year, period} as {filename, contentType, bytes}. Refused
  while the tax contact on company_settings is incomplete or the report has blocking warnings."""
  settings = await ReportRepository(ctx.session).company_settings(ctx.company_id) or {}
  filer = {key: settings.get(column) for key, column in _FILER_COLUMNS.items()}
  if not all(filer.values()):
    return OperationOutcome(ok=False, code="PS_REPORT_MISSING_FILER_INFO")
  try:
    report = await periodisk_sammanstallning.generate_periodisk_sammanstallning(
      ctx.session, ctx.company_id, params["period_type"], params["year"], params["period"]
    )
    file = build_periodisk_sammanstallning_csv(report, filer)
  except PsCsvBuildError as error:
    if error.reason in _PS_REFUSALS:
      return OperationOutcome(ok=False, code=_PS_REFUSALS[error.reason], details={"message": get_error_message(error)})
    return _ps_failed(ctx, error, params)
  except Exception as error:
    return _ps_failed(ctx, error, params)
  return OperationOutcome(ok=True, data={"filename": file.filename, "contentType": file.mime_type, "bytes": file.content})


_FILER_COLUMNS = {
  "organization_number": "org_number",
  "contact_name": "tax_contact_name",
  "contact_phone": "tax_contact_phone",
  "contact_email": "tax_contact_email",
}
_PS_REFUSALS: dict[str, str] = {"BLOCKING_WARNINGS": "PS_REPORT_CSV_BLOCKED_BY_ERRORS", "MISSING_FILER_INFO": "PS_REPORT_MISSING_FILER_INFO"}


def _ps_failed(ctx: OperationContext, error: Exception, params: Mapping[str, Any]) -> OperationOutcome:
  ctx.log.error("periodisk sammanställning CSV failed", error=str(error), **params)
  return OperationOutcome(ok=False, code="PS_REPORT_GENERATION_FAILED", details={"reason": get_error_message(error)})


async def get_vat_eskd_file(ctx: OperationContext, params: Mapping[str, Any]) -> OperationOutcome:
  """getVatEskdFile: the eSKDUpload XML of {period_type, year, period, fiscal_period_id} as {filename, contentType, bytes}. Refused
  without a valid org number, on the reading the builder writes the header with: the file would be rejected."""
  repository = ReportRepository(ctx.session)
  if await repository.company_settings(ctx.company_id) is None:
    return OperationOutcome(ok=False, code="VAT_ESKD_SETTINGS_MISSING")
  org_number = await read_company_org_number(ctx.session, ctx.company_id)
  if not org_number or org_number_key(org_number) is None:
    return OperationOutcome(ok=False, code="VAT_ESKD_ORG_NUMBER_INVALID")
  fiscal_period_id = params.get("fiscal_period_id")
  if fiscal_period_id:
    try:
      known = await repository.readable_fiscal_period(ctx.company_id, fiscal_period_id)
    except Exception as error:
      ctx.log.error("report period lookup failed", error=str(error), periodId=fiscal_period_id)  # noqa: TRY400 - log.error, as the TS logged it
      return OperationOutcome(ok=False, code="REPORT_GENERATION_FAILED")
    if known is None:
      return OperationOutcome(ok=False, code="FISCAL_PERIOD_NOT_FOUND", details={"period_id": fiscal_period_id})
  try:
    declaration = await vat_declaration.calculate_vat_declaration(
      ctx.session, ctx.company_id, params["period_type"], params["year"], params["period"], fiscal_period_id=fiscal_period_id
    )
    period = declaration["period"]
    xml = build_eskd_file(declaration["rutor"], {"orgNumber": org_number, "periodEnd": period["end"]})
  except Exception as error:
    if getattr(error, "code", None) == "VAT_REPORT_FISCAL_YEAR_NOT_FOUND":
      # The caller's to change, not a failed generation: the error names the räkenskapsår that exist and carries the hint.
      return OperationOutcome(
        ok=False,
        code="VAT_REPORT_FISCAL_YEAR_NOT_FOUND",
        message_sv=get_error_message(error),
        message_en=str(error),
        remediation=getattr(error, "remediation", None),
      )
    ctx.log.error("eSKD file generation failed", error=str(error), **params)  # noqa: TRY400 - log.error, as the TS logged it
    reason = get_error_message(error)
    return OperationOutcome(ok=False, code="VAT_REPORT_GENERATION_FAILED", details={} if reason is UNDEFINED else {"reason": reason})
  data = {
    "filename": f"momsdeklaration-{period['start']}--{period['end']}.xml",
    "contentType": "application/xml; charset=ISO-8859-1",
    "bytes": xml.encode("latin-1"),
  }
  return OperationOutcome(ok=True, data=data)
