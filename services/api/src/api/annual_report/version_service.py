"""The frozen versions of an årsredovisning (src/lib/bokslut/arsredovisning/version-service.ts): the read of one. The list,
the content hash and the creation come with closing.api.03."""

from copy import deepcopy
from typing import Any, NamedTuple, cast
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.annual_report import repository
from api.annual_report.compliance_types import AnnualReportVersionSummary, AnnualReportVersionValidationSnapshot
from api.annual_report.types import ArsredovisningData
from api.closing.rows import column_values

_SUMMARY_COLUMNS = (
  "id",
  "version_number",
  "status",
  "framework",
  "content_hash",
  "taxonomy_version",
  "entry_point",
  "finalized_at",
  "created_at",
)


class AnnualReportVersion(NamedTuple):
  """A version as locked. The data are copies: a caller may put later signatures on them."""

  summary: AnnualReportVersionSummary
  report_data: ArsredovisningData
  ixbrl_data: dict[str, Any] | None
  validation_summary: AnnualReportVersionValidationSnapshot


async def get_annual_report_version(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID, version_id: UUID) -> AnnualReportVersion | None:
  row = await repository.version(session, company_id, fiscal_period_id, version_id)
  if row is None:
    return None
  return AnnualReportVersion(
    summary=cast(AnnualReportVersionSummary, column_values(row, _SUMMARY_COLUMNS)),
    report_data=deepcopy(row.report_data),
    ixbrl_data=deepcopy(row.ixbrl_data),
    validation_summary=cast(AnnualReportVersionValidationSnapshot, deepcopy(row.validation_summary)),
  )
