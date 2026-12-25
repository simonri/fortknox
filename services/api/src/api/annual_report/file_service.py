"""The årsredovisning as files, and the iXBRL pre-flight (src/lib/bokslut/arsredovisning/file-service.ts): one
implementation behind the dashboard routes (.../arsredovisning/pdf, /ixbrl, /ixbrl/validate) and the v1 doors, so both
downloads are byte-identical.

- PDF: the live draft from the canonical model, or a frozen version (the report as versioned, with only its version-bound
  signatures put on top). K3 documents render with the K3 template.
- iXBRL (XHTML): the inline XBRL document of the version's entry point, live or from a version.
- validate: the local mirror of Bolagsverket's kontrollera rules plus a generation dry run, so a document that cannot be
  generated is an issue, not an error.

A live read can hold the SIE import read lease (`lease_live_read`): a file must never be rendered from a half-imported
ledger. The dashboard routes already hold it through require_complete_ledger and pass False. Frozen versions stay readable
during an import: their figures were captured from a complete read when the version was made.

Nothing here sends anything to Bolagsverket."""

import math
import re
from collections.abc import Awaitable, Callable
from typing import Any, Literal, NamedTuple, NotRequired, TypedDict, cast
from uuid import UUID

from api.annual_report import repository
from api.annual_report.arsredovisning_k3_pdf import render_arsredovisning_k3_pdf
from api.annual_report.arsredovisning_pdf import render_arsredovisning_pdf
from api.annual_report.compliance_types import AnnualReportProfile
from api.annual_report.ixbrl.revisorspateckning import version_pateckning_facts
from api.annual_report.profile_service import get_annual_report_profile
from api.annual_report.signature_pages import ArsredovisningPdfMode, pdf_mode_for_version_status
from api.annual_report.types import ArsredovisningData, ReportSignature
from api.annual_report.version_service import AnnualReportVersion, get_annual_report_version
from api.annual_report.workflow_schemas import is_auditor_role
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.closing import service as closing
from api.closing.rows import column_values
from api.common.error_messages import get_error_message
from api.common.port_stub import PortStub
from api.common.zod import js_trim
from api.money import from_double, to_double
from api.sie import service as sie

_PAPER_COPY_STATUSES = frozenset({"signed", "filed", "registered"})
_SIGNATURE_COLUMNS = ("role", "signer_name", "signed_at", "pateckning_opinion", "pateckning_firm_name")

# Bolagsverket's maximum iXBRL document size.
MAX_IXBRL_BYTES = 5 * 1024 * 1024


class ArsredovisningFileQuery(TypedDict):
  fiscal_period_id: str
  # A frozen version; absent or None for the live draft.
  version_id: NotRequired[str | None]
  # iXBRL only: proposed dividend in whole SEK for the resultatdisposition (live draft only).
  proposed_dividend: NotRequired[float | None]


class ArsredovisningFile(TypedDict):
  filename: str
  contentType: str
  bytes: bytes
  # The version the file was rendered from, when one was asked for.
  versionId: str | None
  # iXBRL only: how many generation warnings the document carries.
  warningCount: NotRequired[int]


class PreflightIssue(TypedDict):
  code: str
  severity: Literal["error", "warn"]
  message: str


class IxbrlValidation(TypedDict):
  ok: bool
  issues: list[PreflightIssue]
  error_count: int
  warning_count: int
  generated_bytes: int
  entry_point: str
  period: dict[str, str]
  annual_report_version_id: str | None


class _LoadedVersion(NamedTuple):
  version: AnnualReportVersion
  data: ArsredovisningData


def _failed(error: Exception) -> OperationOutcome:
  if isinstance(error, PortStub):
    raise error
  if re.search("not found", str(error), re.IGNORECASE):
    return OperationOutcome(ok=False, code="PERIOD_NOT_FOUND")
  return OperationOutcome(ok=False, code="UNKNOWN_ERROR", error=error)


async def _leased[T](ctx: OperationContext, lease: bool, read: Callable[[], Awaitable[T]]) -> T:
  return await sie.with_sie_period_read(ctx.session, ctx.company_id, "report_export", read) if lease else await read()


async def _render_pdf(data: ArsredovisningData, mode: ArsredovisningPdfMode) -> bytes:
  """K3 documents need the kassaflöde and equity pages and the richer noter; K2 (the default) keeps its template."""
  render = render_arsredovisning_k3_pdf if data["accounting_framework"] == "k3" else render_arsredovisning_pdf
  return await render(data, mode)


def _safe(period_end: str) -> str:
  """A stray quote or newline in the date can never break the header."""
  return re.sub(r"[^\w.-]", "_", period_end, flags=re.ASCII)


def _with_auditor_pateckning(data: ArsredovisningData, profile: AnnualReportProfile) -> ArsredovisningData:
  """The live draft's revisorspåteckning facts, as the profile holds them now: the revisor gives them after the board
  signed. A locked version reads version_pateckning_facts instead."""
  data["auditor_pateckning"] = {
    "required": profile["auditor_report_required"] is True,
    "firm_name": js_trim(profile["auditor_firm_name"] or "") or None,
    "opinion": profile["auditor_opinion"],
  }
  return data


async def _version_report_with_signatures(ctx: OperationContext, fiscal_period_id: str, version_id: str) -> _LoadedVersion | None:
  """A locked version's report with what is given after the lock put on top, and nothing else, so the version renders as it
  was signed (BFL 7 kap. 1 §): its version-bound signer slots and, only when the version itself carries a revisor slot, the
  revisorspåteckning frozen on the signed ones. A version without a revisor slot renders no påteckning, whatever the profile
  says now."""
  period, version = UUID(fiscal_period_id), UUID(version_id)
  loaded = await get_annual_report_version(ctx.session, ctx.company_id, period, version)
  if loaded is None:
    return None
  data = loaded.report_data
  rows = [column_values(row, _SIGNATURE_COLUMNS) for row in await repository.version_signatures(ctx.session, ctx.company_id, period, version)]
  data["signatures"] = [ReportSignature(role=row["role"], name=row["signer_name"], signed_at=row["signed_at"]) for row in rows]
  # The profile matters only while a revisor slot is pending.
  pending = any(is_auditor_role(row["role"]) and not row["signed_at"] for row in rows)
  facts = version_pateckning_facts(rows, await get_annual_report_profile(ctx.session, ctx.company_id, period) if pending else None)
  if facts:
    data["auditor_pateckning"] = {"required": True, "firm_name": facts.firm_name, "opinion": facts.opinion}
  else:
    data.pop("auditor_pateckning", None)
  return _LoadedVersion(loaded, data)


async def get_arsredovisning_e_signing_pdf(ctx: OperationContext, fiscal_period_id: str, version_id: str) -> OperationOutcome:
  """The copy of a locked version the board signs with BankID (render 'e_signing'): no dates and no lines to fill in, so the
  bytes do not change as signatures land. Only a version waiting for signatures."""
  try:
    loaded = await _version_report_with_signatures(ctx, fiscal_period_id, version_id)
    if loaded is None:
      return OperationOutcome(ok=False, code="NOT_FOUND")
    if loaded.version.summary["status"] != "ready_for_signature":
      return OperationOutcome(ok=False, code="SIGNING_SUBJECT_CHANGED")
    file: ArsredovisningFile = {
      "filename": f"arsredovisning-{_safe(loaded.data['fiscal_period']['period_end'])}-for-signering.pdf",
      "contentType": "application/pdf",
      "bytes": await _render_pdf(loaded.data, "e_signing"),
      "versionId": version_id,
    }
    return OperationOutcome(ok=True, data=file)
  except Exception as error:
    return _failed(error)


async def get_arsredovisning_pdf_file(ctx: OperationContext, query: ArsredovisningFileQuery, *, lease_live_read: bool) -> OperationOutcome:
  """An OperationOutcome whose data is an ArsredovisningFile."""
  fiscal_period_id, version_id = query["fiscal_period_id"], query.get("version_id") or None

  async def render(data: ArsredovisningData, version_status: str | None) -> ArsredovisningFile:
    # Only a version locked for signature prints blank signature and intyg lines to fill in by hand; the live draft and
    # versionsutkast explain those pages instead.
    content = await _render_pdf(data, pdf_mode_for_version_status(version_status))
    suffix = "papperskopia" if version_status in _PAPER_COPY_STATUSES else "utkast"
    return {
      "filename": f"arsredovisning-{_safe(data['fiscal_period']['period_end'])}-{suffix}.pdf",
      "contentType": "application/pdf",
      "bytes": content,
      "versionId": version_id,
    }

  async def live() -> ArsredovisningFile:
    model = await closing.build_canonical_annual_report(ctx.session, ctx.company_id, fiscal_period_id, stage="draft", include_ixbrl=False)
    return await render(_with_auditor_pateckning(model["report"], model["profile"]), None)

  try:
    if version_id:
      loaded = await _version_report_with_signatures(ctx, fiscal_period_id, version_id)
      if loaded is None:
        return OperationOutcome(ok=False, code="NOT_FOUND")
      return OperationOutcome(ok=True, data=await render(loaded.data, loaded.version.summary["status"]))
    return OperationOutcome(ok=True, data=await _leased(ctx, lease_live_read, live))
  except Exception as error:
    return _failed(error)


async def _load_ixbrl_input(ctx: OperationContext, query: ArsredovisningFileQuery) -> dict[str, Any] | None:
  version_id, dividend = query.get("version_id"), query.get("proposed_dividend")
  if version_id:
    return await closing.get_version_ixbrl_input(ctx.session, ctx.company_id, query["fiscal_period_id"], version_id)
  stated = dividend is not None and math.isfinite(dividend)
  return await closing.build_ixbrl_input(
    ctx.session, ctx.company_id, query["fiscal_period_id"], proposed_dividend=from_double(to_double(cast(float, dividend))) if stated else None
  )


async def get_arsredovisning_ixbrl_file(ctx: OperationContext, query: ArsredovisningFileQuery, *, lease_live_read: bool) -> OperationOutcome:
  """An OperationOutcome whose data is an ArsredovisningFile with its warningCount."""
  version_id = query.get("version_id") or None

  async def produce() -> OperationOutcome:
    input_ = await _load_ixbrl_input(ctx, query)
    if input_ is None:
      return OperationOutcome(ok=False, code="NOT_FOUND")
    document = closing.generate_ixbrl_document(input_)
    file: ArsredovisningFile = {
      "filename": f"arsredovisning-{_safe(input_['period']['end'])}.xhtml",
      "contentType": "application/xhtml+xml; charset=utf-8",
      "bytes": document["xhtml"].encode(),
      "versionId": version_id,
      "warningCount": len(document["warnings"]),
    }
    return OperationOutcome(ok=True, data=file)

  try:
    return await _leased(ctx, lease_live_read and not version_id, produce)
  except Exception as error:
    return _failed(error)


def _dry_run(input_: dict[str, Any]) -> tuple[int, list[PreflightIssue]]:
  """Generate the document and throw it away: its size in bytes, and what that found. A document that cannot even be
  generated must block, with the reason in the issue list rather than a raw error."""
  try:
    document = closing.generate_ixbrl_document(input_)
    size = len(document["xhtml"].encode())
  except PortStub:
    raise
  except Exception as error:
    message = f"iXBRL-dokumentet kunde inte genereras: {get_error_message(error)}"
    return 0, [{"code": "ACC-GEN", "severity": "error", "message": message}]
  # What the generator itself noticed while writing the document (a figure it had to leave untagged). The input's own
  # warnings are already issues from the preflight.
  issues: list[PreflightIssue] = [
    {"code": "ACC-WARN", "severity": "warn", "message": warning} for warning in document["warnings"] if warning not in input_["warnings"]
  ]
  if size >= MAX_IXBRL_BYTES:
    issues.append({"code": "5006", "severity": "error", "message": "Dokumentet överstiger Bolagsverkets maxstorlek 5 MB."})
  return size, issues


async def validate_arsredovisning_ixbrl(ctx: OperationContext, query: ArsredovisningFileQuery) -> OperationOutcome:
  """An OperationOutcome whose data is an IxbrlValidation."""
  try:
    input_ = await _load_ixbrl_input(ctx, query)
    if input_ is None:
      return OperationOutcome(ok=False, code="NOT_FOUND")
    preflight = closing.run_preflight_checks(input_)
    generated_bytes, found = _dry_run(input_)
    issues: list[PreflightIssue] = [*preflight["issues"], *found]
    error_count = sum(issue["severity"] == "error" for issue in issues)
    validation: IxbrlValidation = {
      "ok": error_count == 0,
      "issues": issues,
      "error_count": error_count,
      "warning_count": len(issues) - error_count,
      "generated_bytes": generated_bytes,
      "entry_point": input_["entry_point_id"],
      "period": input_["period"],
      "annual_report_version_id": query.get("version_id") or None,
    }
    return OperationOutcome(ok=True, data=validation)
  except Exception as error:
    return _failed(error)
