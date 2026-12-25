"""The declaration files the dashboard and the v1 API both hand out (src/lib/reports/filing-report-service.ts). buildSruZip is
ported ahead by reports.api.01; the rest comes with reports.api.04."""

import io
import zipfile
from collections.abc import Mapping
from typing import Any

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.port_stub import PortStub


def build_sru_zip(submission: Mapping[str, str]) -> bytes:
  """buildSruZip: the two SRU files Skatteverket takes ({infoSru, blanketterSru}), in ISO 8859-1 (UTF-8 mojibakes å/ä/ö and is
  rejected at upload), zipped."""
  packed = io.BytesIO()
  with zipfile.ZipFile(packed, "w") as archive:
    archive.writestr("INFO.SRU", submission["infoSru"].encode("latin-1", "replace"))
    archive.writestr("BLANKETTER.SRU", submission["blanketterSru"].encode("latin-1", "replace"))
  return packed.getvalue()


async def get_periodisk_sammanstallning_csv(ctx: OperationContext, params: Mapping[str, Any]) -> OperationOutcome:
  """getPeriodiskSammanstallningCsv: the SKV574008 file of {period_type, year, period} as {filename, contentType, bytes}, or the
  refusal (PS_REPORT_MISSING_FILER_INFO, PS_REPORT_CSV_BLOCKED_BY_ERRORS, PS_REPORT_GENERATION_FAILED). Stub (PLAN 4.10)."""
  raise PortStub("src/lib/reports/filing-report-service.ts:getPeriodiskSammanstallningCsv")
