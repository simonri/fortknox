"""The declaration files the dashboard and the v1 API both hand out (src/lib/reports/filing-report-service.ts). buildSruZip and
getPeriodiskSammanstallningCsv are ported ahead by reports.api.01; the rest comes with reports.api.04."""

import io
import zipfile
from collections.abc import Mapping
from typing import Any

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.error_messages import get_error_message
from api.reports import periodisk_sammanstallning
from api.reports.periodisk_sammanstallning_csv import PsCsvBuildError, build_periodisk_sammanstallning_csv
from api.reports.repository import ReportRepository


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
