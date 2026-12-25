"""The frozen versions of an årsredovisning (src/lib/bokslut/arsredovisning/version-service.ts), and the functions
create_annual_report_version, create_annual_report_version_with_signatures and prepare_annual_report_signature_slots."""

import hashlib
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import asdict, is_dataclass
from datetime import datetime
from typing import Any, NamedTuple, TypedDict, cast
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.annual_report import repository
from api.annual_report.completeness import statements_of, validate_statement_integrity
from api.annual_report.compliance_types import AnnualReportVersionSummary, AnnualReportVersionValidationSnapshot, CanonicalAnnualReport
from api.annual_report.ixbrl.entry_points import get_entry_point
from api.annual_report.types import ArsredovisningData
from api.bookkeeping.rows import pg_error_message
from api.closing.rows import column_values
from api.common.db import current_db_context
from api.common.js_json import js_stringify, to_js_value
from api.companies.permissions import caller_can_write_company
from api.models import closing as models
from api.parties.rpc import RpcError

_CHECK_VIOLATION = "23514"
_INSUFFICIENT_PRIVILEGE = "42501"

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


class VersionContent(TypedDict):
  """What a version freezes, as JSON values."""

  schema_version: str
  framework: str
  report_data: dict[str, Any]
  ixbrl_data: dict[str, Any] | None
  content_hash: str
  taxonomy_version: str | None
  entry_point: str | None
  validation_summary: dict[str, Any]


def has_statement_integrity_errors(model: CanonicalAnnualReport) -> bool:
  ixbrl = model["ixbrl"]
  return bool(validate_statement_integrity(model["report"], statements_of(ixbrl) if ixbrl else None))


def _json_value(value: Any) -> Any:
  """A part of the model as JSON holds it: the amounts as numbers, the iXBRL input's statement records as objects."""
  if is_dataclass(value) and not isinstance(value, type):
    return _json_value(asdict(value))
  if isinstance(value, Mapping):
    return {key: _json_value(item) for key, item in value.items()}
  if isinstance(value, list | tuple):
    return [_json_value(item) for item in value]
  return to_js_value(value)


def _with_sorted_keys(value: Any) -> Any:
  if isinstance(value, dict):
    return {key: _with_sorted_keys(value[key]) for key in sorted(value)}
  return [_with_sorted_keys(item) for item in value] if isinstance(value, list) else value


def annual_report_content_hash(model: CanonicalAnnualReport) -> str:
  """The sha256 of what a version locks. The signing dates and the intyg's own date are left out: they come after the lock."""
  report = {**model["report"], "signatures": [{"role": slot["role"], "name": slot["name"], "signed_at": None} for slot in model["report"]["signatures"]]}
  ixbrl = model["ixbrl"]
  if ixbrl:
    signatures = ixbrl["underskrifter"]
    ixbrl = {
      **ixbrl,
      "underskrifter": {**signatures, "dateringsdatum": None, "signers": [{**signer, "signed_date": None} for signer in signatures["signers"]]},
      "faststallelseintyg": {**ixbrl["faststallelseintyg"], "genererat_datum": None},
    }
  content = {
    "schema_version": model["schema_version"],
    "company_id": model["company_id"],
    "fiscal_period_id": model["fiscal_period_id"],
    "entity_type": model["entity_type"],
    "report": report,
    "profile": model["profile"],
    "disclosures": model["disclosures"],
    "ixbrl": ixbrl,
  }
  return hashlib.sha256(js_stringify(_with_sorted_keys(_json_value(content))).encode()).hexdigest()


async def list_annual_report_versions(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> list[AnnualReportVersionSummary]:
  """The versions of a fiscal period, newest first."""
  summaries: list[AnnualReportVersionSummary] = []
  for row in await repository.versions(session, company_id, fiscal_period_id):
    summary = cast(AnnualReportVersionSummary, column_values(row, _SUMMARY_COLUMNS))
    intyg = (row.ixbrl_data or {}).get("faststallelseintyg")
    summary["digital_filing_eligible"] = (row.validation_summary or {}).get("digital_filing_eligible") is True
    summary["certificate_signer"] = (
      {"first_name": intyg["signer_first_name"], "last_name": intyg["signer_last_name"], "role": intyg["signer_role"]} if intyg else None
    )
    summaries.append(summary)
  return summaries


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


async def _create_draft(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID, user_id: UUID, content: VersionContent) -> models.AnnualReportVersion:
  """The period's version with this content: the one it has, else a new draft numbered after the newest."""
  await repository.lock_versions(session, company_id, fiscal_period_id)
  existing = await repository.version_with_content(session, company_id, fiscal_period_id, content["content_hash"])
  if existing:
    return existing
  number, previous_id = await repository.latest_version(session, company_id, fiscal_period_id) or (0, None)
  return await repository.insert_version(
    session,
    company_id=company_id,
    fiscal_period_id=fiscal_period_id,
    user_id=user_id,
    version_number=number + 1,
    status="draft",
    supersedes_version_id=previous_id,
    **content,
  )


async def create_draft_version(
  session: AsyncSession, company_id: UUID, fiscal_period_id: UUID, user_id: UUID, content: VersionContent
) -> models.AnnualReportVersion:
  """The create_annual_report_version function, called as the user."""
  context = current_db_context(session)
  if context is not None and context.user_id is not None:
    if context.user_id != user_id:
      raise RpcError("Annual report version user must match authenticated user", _INSUFFICIENT_PRIVILEGE)
    # The insert policy's role check: the table has no writer role trigger.
    if not await caller_can_write_company(session, company_id):
      raise RpcError('new row violates row-level security policy for table "annual_report_versions"', _INSUFFICIENT_PRIVILEGE)
  async with session.begin_nested():
    return await _create_draft(session, company_id, fiscal_period_id, user_id, content)


async def prepare_signature_slots(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID, version_id: UUID, user_id: UUID) -> None:
  """The prepare_annual_report_signature_slots function: bind the pending roster to a locked version. Without a roster the signers of
  the version before it sign this one too, but a version that has its slots already (the same content locked again) keeps them."""
  bound = await repository.bind_roster(session, company_id, fiscal_period_id, version_id)
  if bound == 0 and not await repository.version_signatures(session, company_id, fiscal_period_id, version_id):
    await repository.copy_latest_roster(session, company_id, user_id, fiscal_period_id, version_id)


def _check_final_content(company_id: UUID, fiscal_period_id: UUID, content: VersionContent) -> None:
  report, validation = content["report_data"], content["validation_summary"]
  if (report.get("fiscal_period") or {}).get("id") != str(fiscal_period_id) or report.get("accounting_framework") != content["framework"]:
    raise RpcError("Annual report payload does not match its company framework or fiscal period", _CHECK_VIOLATION)
  profile = validation.get("profile")
  if (
    validation.get("ok") is not True
    or validation.get("error_count") != 0
    or validation.get("stage") != "signing"
    or not isinstance(profile, dict)
    or not isinstance(validation.get("disclosures"), dict)
    or not isinstance(validation.get("eligibility"), dict)
    or profile.get("company_id") != str(company_id)
    or profile.get("fiscal_period_id") != str(fiscal_period_id)
  ):
    raise RpcError("Annual report finalization requires a complete server validation snapshot", _CHECK_VIOLATION)


async def create_final_version(
  session: AsyncSession, company_id: UUID, fiscal_period_id: UUID, user_id: UUID, content: VersionContent
) -> models.AnnualReportVersion:
  """The create_annual_report_version_with_signatures function: lock a version for signing and bind the signer roster to it. Only the
  workflow service calls it (the TS ran it as the trusted service role), so it asks nothing about the caller."""
  _check_final_content(company_id, fiscal_period_id, content)
  confirmed = await repository.signer_roster_confirmed_at(session, company_id, fiscal_period_id)
  stated = content["validation_summary"]["profile"].get("signer_roster_confirmed_at")
  if confirmed is None or stated is None or datetime.fromisoformat(stated) != confirmed:
    raise RpcError("Annual report signer roster must be confirmed against the current company representatives", _CHECK_VIOLATION)

  async with session.begin_nested():
    version = await _create_draft(session, company_id, fiscal_period_id, user_id, content)
    if version.status == "draft":
      version = await repository.finalize_version(session, version, user_id)
    if version.status == "ready_for_signature":
      await prepare_signature_slots(session, company_id, fiscal_period_id, version.id, user_id)
      if not await repository.version_signatures(session, company_id, fiscal_period_id, version.id):
        raise RpcError("Annual report version requires at least one signer slot", _CHECK_VIOLATION)
    return version


async def create_annual_report_version(session: AsyncSession, user_id: UUID, model: CanonicalAnnualReport, *, finalize: bool) -> AnnualReportVersionSummary:
  """Freeze the report as a draft snapshot, or as the version that gets signed. The whole row."""
  if has_statement_integrity_errors(model):
    raise ValueError("Annual report has inconsistent financial statements and cannot be versioned")
  if finalize and not model["validation"]["ok"]:
    raise ValueError("Annual report has blocking validation errors and cannot be finalized")
  eligibility = model["eligibility"]
  validation: AnnualReportVersionValidationSnapshot = {
    **model["validation"],
    "digital_filing_eligible": eligibility["digital_filing_eligible"],
    "digital_issues": eligibility["digital_issues"],
    "profile": model["profile"],
    "disclosures": model["disclosures"],
    "eligibility": eligibility,
  }
  entry_point = model["ixbrl"]["entry_point_id"] if model["ixbrl"] else None
  content: VersionContent = {
    "schema_version": model["schema_version"],
    "framework": model["report"]["accounting_framework"],
    "report_data": _json_value(model["report"]),
    "ixbrl_data": _json_value(model["ixbrl"]),
    "content_hash": annual_report_content_hash(model),
    "taxonomy_version": get_entry_point(entry_point).taxonomy_version if entry_point else None,
    "entry_point": entry_point,
    "validation_summary": _json_value(validation),
  }
  create = create_final_version if finalize else create_draft_version
  try:
    row = await create(session, UUID(model["company_id"]), UUID(model["fiscal_period_id"]), user_id, content)
  except (DBAPIError, RpcError) as error:
    message = pg_error_message(error) if isinstance(error, DBAPIError) else error.message
    raise RuntimeError(f"Failed to create annual report version: {message}") from error
  return cast(AnnualReportVersionSummary, column_values(row))
