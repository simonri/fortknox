"""The background register import's routes of the arcim-migration integration (port of
src/extensions/general/arcim-migration/lib/migration-job-routes.ts): POST and GET /migration-jobs, and POST
/migration-jobs/run, /retry and /accept. The dispatcher supplies MFA, the company and the write-role gate; the job itself is
run by the migration worker (api.migration_providers.service.run_provider_migration_worker), nudged after the commit."""

import asyncio
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Annotated, Any, Final, Literal

from pydantic import ConfigDict
from sqlalchemy import select
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from api.accounts.ops import attempt
from api.bookkeeping.rows import pg_row
from api.bookkeeping.sie_import_in_place import SIE_IMPORT_IN_PLACE_SQL
from api.common.errors import error_response_from_code
from api.common.structured_errors import get_error_entry
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import ZodModel, ZString, max_len, min_len, safe_parse, uuid
from api.integrations.types import ApiRouteDefinition, ExtensionContext
from api.migration_providers import provider_client, service
from api.migration_providers.company_mismatch import company_mismatch_messages
from api.migration_providers.invoice_scope import MigrationJobScope, fiscal_year_scope_from_imports
from api.migration_providers.migration_contract import MIGRATION_ISSUE_PHASES, MIGRATION_RESOURCES, is_transient_issue_code
from api.migration_providers.migration_job_worker import failure_code
from api.migration_providers.migration_payload import open_migration_payload
from api.migration_providers.provider_client import ProviderCompanyMismatchError
from api.migration_providers.provider_errors import subscription_refusal
from api.migration_providers.route_common import response_log
from api.models.import_export import MigrationJob, MigrationJobChunk
from api.parties.rpc import RpcError

ISSUE_LIMIT: Final = 500
"""Records listed for review per read; the counts cover the rest."""
LABEL_LIMIT: Final = 200
"""Source snapshots opened per read to name the listed records."""


class _CreateSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  consentId: Annotated[ZString, uuid()]
  resources: Annotated[list[Literal["customers", "suppliers", "salesInvoices", "supplierInvoices"]], min_len(1), max_len(4)]
  allSupplierInvoices: bool = False
  """Fortnox's paid supplier invoices too, for this sync only."""


class _JobSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  jobId: Annotated[ZString, uuid()]
  consentId: Annotated[ZString, uuid()] | None = None


class _AcceptSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  jobId: Annotated[ZString, uuid()]


type _Text = tuple[str, str]
"""The Swedish and the English sentence."""

_CONTINUE_FAILED: Final[_Text] = (
  "Importen kunde inte fortsätta. Dina sparade framsteg finns kvar.",
  "The import could not continue. Your saved progress is preserved.",
)
_ACCEPT_FAILED: Final[_Text] = (
  "Importen kunde inte godkännas. Inget har ändrats, försök igen.",
  "The import could not be accepted. Nothing has changed, try again.",
)


def _error(code: str, status: int, sentence: _Text = _CONTINUE_FAILED) -> JSONResponse:
  return JSONResponse({"error": {"code": code, "message": sentence[0], "message_en": sentence[1]}}, status_code=status)


def _registry_refusal(code: str, status: int) -> JSONResponse:
  """A refusal of a register fetch in the registry's words when the code has an entry there: why, and what to do. The
  route's own sentence is for its operational failures; answering every refusal with it hid the reason."""
  entry = get_error_entry(code)
  return _error(code, status, (entry.message_sv, entry.message_en) if entry else _CONTINUE_FAILED)


async def _source_identity_refusal(ctx: ExtensionContext, consent_id: str) -> JSONResponse | None:
  """Fill the consent's durable source identity from the provider before the job RPC needs it. A response only when the
  credentials open another company, or the customer's subscription refuses; the RPC judges the rest and names what is
  missing."""
  try:
    outcome = await provider_client.ensure_consent_source_identity(ctx.session, ctx.company_id, consent_id)
  except ProviderCompanyMismatchError as error:
    message_sv, message_en = company_mismatch_messages(error)
    return error_response_from_code(
      "PROVIDER_COMPANY_MISMATCH",
      response_log,
      message_sv=message_sv,
      message_en=message_en,
      details={
        "expectedOrgNumber": error.expected_org_number,
        "actualOrgNumber": error.actual_org_number,
        "actualCompanyName": error.actual_company_name,
      },
    )
  except Exception as error:
    refused = subscription_refusal(error)
    if refused:
      return error_response_from_code(refused, response_log, details={"consentId": consent_id})
    ctx.log.warn("provider migration source identity lookup failed", {"consentId": consent_id, "reason": str(error)})
    return None
  if outcome != "present":
    ctx.log.info("provider migration source identity", {"consentId": consent_id, "outcome": outcome})
  return None


def _log_refusal(ctx: ExtensionContext, error: RpcError, consent_id: str) -> None:
  """The RPC raises bare codes; which one, so a 409 is never anonymous."""
  ctx.log.warn("create_provider_migration_job refused", {"consentId": consent_id, "failure": failure_code(error), "pgCode": error.code})


# ── The status and its review ─────────────────────────────────────────────────────────────────────────────────────


def _finite(value: Any) -> float | None:
  if isinstance(value, bool) or not isinstance(value, int | float | Decimal) or not Decimal(value).is_finite():
    return None
  return float(value) if isinstance(value, Decimal) else value


def _label_from_snapshot(resource: str, payload: str) -> dict[str, Any] | None:
  """Name a record from its own source snapshot: the number, date, amount and party the user knows it by in the source
  system. Read only for display; a snapshot that cannot be opened names nothing."""
  try:
    dto = open_migration_payload(payload)
  except Exception:
    return None
  if resource in ("customers", "suppliers"):
    number = dto.get("customerNumber" if resource == "customers" else "supplierNumber")
    return {"number": number or None, "date": None, "amount": None, "currency": None, "party": (dto.get("party") or {}).get("name") or None}
  issued = dto.get("issueDate")
  payable = (dto.get("legalMonetaryTotal") or {}).get("payableAmount") or {}
  party = dto.get("customer" if resource == "salesInvoices" else "supplier") or {}
  return {
    "number": dto.get("invoiceNumber") or None,
    "date": issued[:10] if isinstance(issued, str) and issued else None,
    # An invoice with no total in its own currency carries a placeholder 0.
    "amount": None if dto.get("totalUnresolved") else _finite(payable.get("value")),
    "currency": dto.get("currencyCode") or None,
    "party": party.get("name") or None,
  }


def _label_from_receipt(receipt: Mapping[str, Any]) -> dict[str, Any] | None:
  """Without a snapshot label, an imported record still has its receipt."""
  link = receipt.get("link")
  if not link:
    return None
  amount = _finite(link.get("totalSek"))
  return {
    "number": link.get("invoiceNumber") or None,
    "date": link.get("invoiceDate") or None,
    "amount": amount,
    "currency": None if amount is None else "SEK",
    "party": None,
  }


def _repeated(row: Mapping[str, Any]) -> bool:
  """The last retry ended with the code the record already had."""
  previous = (row["receipt"] or {}).get("previous_error_code")
  return bool(previous) and previous == (row["error_code"] or "MIGRATION_RETRY")


def _issue(row: Mapping[str, Any], label: dict[str, Any] | None) -> dict[str, Any]:
  receipt = row["receipt"] or {}
  voucher = (receipt.get("link") or {}).get("sourceVoucher") or {}
  number, review = _finite(voucher.get("number")), receipt.get("review")
  return {
    "id": str(row["id"]),
    "resource": row["resource"],
    "source_id": row["source_id"],
    "error_code": row["error_code"] or "MIGRATION_RETRY",
    "error_phase": row["error_phase"] if row["error_phase"] in MIGRATION_ISSUE_PHASES else None,
    # A record that failed after its import phase is in Fortknox already.
    "imported": row["target_id"] is not None,
    "target_id": None if row["target_id"] is None else str(row["target_id"]),
    "repeated": _repeated(row),
    "label": label or _label_from_receipt(receipt),
    "voucher": None if number is None else {"series": voucher.get("series"), "number": number},
    "review": review if review and isinstance(review, dict | list) else None,
  }


def _needing_attention(ctx: ExtensionContext, job_id: Any, *columns: Any) -> Any:
  return select(*columns).where(
    MigrationJobChunk.company_id == ctx.company_id, MigrationJobChunk.job_id == job_id, MigrationJobChunk.state == "needs_attention"
  )


async def _every_record_repeated(ctx: ExtensionContext, job_id: Any) -> bool:
  """Whether every record that needs attention, listed or not, failed again the same way and none for a passing reason.
  Read only for a review with more records than it lists: leaving the retry on offer there is the loop the review ends."""
  rows = (await ctx.session.execute(_needing_attention(ctx, job_id, MigrationJobChunk.error_code, MigrationJobChunk.receipt))).mappings().all()
  return bool(rows) and all(_repeated(row) and not is_transient_issue_code(row["error_code"]) for row in rows)


async def _read_job(ctx: ExtensionContext, job_id: str | None = None) -> dict[str, Any] | None:
  """The company's job by id, or its latest job."""
  query = select(*MigrationJob.__table__.columns).where(MigrationJob.company_id == ctx.company_id)
  if job_id:
    query = query.where(MigrationJob.id == job_id)
  row = (await ctx.session.execute(query.order_by(MigrationJob.created_at.desc()).limit(1))).mappings().first()
  return pg_row(row) if row is not None else None


async def _read_issues(ctx: ExtensionContext, job_id: Any) -> list[dict[str, Any]]:
  order = (MigrationJobChunk.resource_order, MigrationJobChunk.id)
  facts = ("id", "resource", "source_id", "error_code", "error_phase", "target_id", "receipt")
  listed = _needing_attention(ctx, job_id, *(getattr(MigrationJobChunk, fact) for fact in facts)).order_by(*order).limit(ISSUE_LIMIT)
  rows = (await ctx.session.execute(listed)).mappings().all()
  named = _needing_attention(ctx, job_id, MigrationJobChunk.id, MigrationJobChunk.payload).order_by(*order).limit(LABEL_LIMIT)
  payloads: dict[Any, str] = {row.id: row.payload for row in await ctx.session.execute(named)}
  labels = await asyncio.to_thread(lambda: {row["id"]: _label_from_snapshot(row["resource"], payloads[row["id"]]) for row in rows if row["id"] in payloads})
  return [_issue(row, labels.get(row["id"])) for row in rows]


async def read_migration_status(ctx: ExtensionContext, job_id: str | None = None) -> dict[str, Any] | None:
  """readMigrationStatus: the job, its counts per register, and the records to review once it has stopped (a paused job
  shows what failed so far, a finished one what the user is asked to accept)."""
  job = await _read_job(ctx, job_id)
  if job is None:
    return None
  reviewable = job["state"] in ("needs_attention", "completed")
  counts = await service.provider_migration_counts(ctx.session, job["id"])
  issues = await _read_issues(ctx, job["id"]) if reviewable else []
  total = sum(count["needs_attention"] for count in counts)
  acceptable = job["phase"] == "completed" and job["state"] == "needs_attention"
  truncated = reviewable and len(issues) < total
  # Declined as outside the imported years before more years were imported: a retry judges them again (crm#2002).
  stale_outside_years = sum(count.get("outside_years_stale") or 0 for count in counts)
  # Nothing changed: another retry would only repeat this outcome. The listed records decide first; the rest are read only
  # when those all repeated.
  unchanged = (
    acceptable
    and total > 0
    and stale_outside_years == 0
    and all(issue["repeated"] and not is_transient_issue_code(issue["error_code"]) for issue in issues)
    and (not truncated or await _every_record_repeated(ctx, job["id"]))
  )
  return {
    "job": job,
    "counts": counts,
    "issues": issues,
    "review": {"total": total, "acceptable": acceptable, "truncated": truncated, "unchanged": unchanged, "staleOutsideYears": stale_outside_years},
  }


# ── The routes ───────────────────────────────────────────────────────────────────────────────────────────────────


async def _create_job(ctx: ExtensionContext, consent_id: str, resources: Sequence[str], scope: Any) -> dict[str, Any]:
  return await service.create_provider_migration_job(ctx.session, ctx.company_id, ctx.user_id, consent_id, resources, scope)


async def create(request: Request, ctx: ExtensionContext) -> Response:
  """POST /migration-jobs: queue a fetch of the chosen registers."""
  try:
    body = await validate_body(request, _CreateSchema)
  except ValidationFailed as failed:
    return failed.response
  resources = [resource for resource in MIGRATION_RESOURCES if resource in body.resources]
  consent = await attempt(
    ctx.session,
    "SELECT id FROM provider_consents WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND status IN (0, 1)",
    {"id": body.consentId, "c": ctx.company_id},
  )
  if consent.error is not None:
    return _error("MIGRATION_LOOKUP_FAILED", 500)
  if consent.first is None:
    return _registry_refusal("PROVIDER_CONSENT_NOT_FOUND", 404)
  imports = await attempt(
    ctx.session,
    f"SELECT fiscal_year_start, fiscal_year_end FROM sie_imports WHERE company_id = CAST(:c AS uuid) AND {SIE_IMPORT_IN_PLACE_SQL}",
    {"c": ctx.company_id},
  )
  if imports.error is not None:
    return _error("MIGRATION_LOOKUP_FAILED", 500)
  if not imports.rows:
    return _registry_refusal("PROVIDER_SIE_IMPORT_REQUIRED", 400)
  refusal = await _source_identity_refusal(ctx, body.consentId)
  if refusal is not None:
    return refusal
  # The request for paid supplier invoices rides on the job's own scope, so a resumed or reconnected job keeps it and the
  # next sync starts without it (crm#1114).
  years = fiscal_year_scope_from_imports(imports.rows)
  scope: MigrationJobScope | None = {**years} if years else None
  if body.allSupplierInvoices and "supplierInvoices" in resources:
    scope = {**(scope or {}), "allSupplierInvoices": True}
  try:
    job = await _create_job(ctx, body.consentId, resources, scope)
  except RpcError as error:
    _log_refusal(ctx, error, body.consentId)
    return _registry_refusal(failure_code(error), 409)
  service.run_provider_migration_worker_after_commit(job["id"])
  return JSONResponse({"data": {"jobId": str(job["id"])}}, status_code=202)


async def read(request: Request, ctx: ExtensionContext) -> Response:
  """GET /migration-jobs?jobId=: a job's status, the latest one's without an id, or null."""
  job_id = request.query_params.get("jobId")
  if job_id and not safe_parse(Annotated[ZString, uuid()], job_id).success:
    return _error("VALIDATION_ERROR", 400)
  result = await read_migration_status(ctx, job_id)
  if result is None and job_id:
    return _error("NOT_FOUND", 404)
  return JSONResponse({"data": result}, headers={"Cache-Control": "no-store"})


async def _named_job(request: Request, ctx: ExtensionContext) -> tuple[_JobSchema, dict[str, Any]] | Response:
  try:
    body = await validate_body(request, _JobSchema)
  except ValidationFailed as failed:
    return failed.response
  job = await _read_job(ctx, body.jobId)
  return (body, job) if job is not None else _error("NOT_FOUND", 404)


def _continued(job: Mapping[str, Any]) -> Response:
  service.run_provider_migration_worker_after_commit(job["id"])
  return JSONResponse({"data": {"jobId": job["id"]}}, status_code=202)


async def run(request: Request, ctx: ExtensionContext) -> Response:
  """POST /migration-jobs/run: nudge the worker on a job."""
  named = await _named_job(request, ctx)
  return named if isinstance(named, Response) else _continued(named[1])


async def retry(request: Request, ctx: ExtensionContext) -> Response:
  """POST /migration-jobs/retry: queue a stopped job again, on a renewed consent of the same source when one is given."""
  named = await _named_job(request, ctx)
  if isinstance(named, Response):
    return named
  body, job = named
  if job["state"] not in ("needs_attention", "retry_wait"):
    return _error("MIGRATION_NOT_RETRYABLE", 409)
  if body.consentId:
    refusal = await _source_identity_refusal(ctx, body.consentId)
    if refusal is not None:
      return refusal
    try:
      await _create_job(ctx, body.consentId, job["resources"], job["fiscal_year_scope"])
    except RpcError as error:
      _log_refusal(ctx, error, body.consentId)
      return _error("MIGRATION_RECONNECT_MISMATCH", 409)
  try:
    await service.retry_provider_migration_job(ctx.session, job["id"], ctx.company_id, ctx.user_id)
  except RpcError:
    return _error("MIGRATION_RETRY_FAILED", 409)
  return _continued(job)


async def accept(request: Request, ctx: ExtensionContext) -> Response:
  """POST /migration-jobs/accept: finish a job whose every record has an outcome, with the records that still need
  attention. They keep their state and reason, so the result goes on listing them; nothing is dropped or retried."""
  try:
    body = await validate_body(request, _AcceptSchema)
  except ValidationFailed as failed:
    return failed.response
  found = await attempt(
    ctx.session,
    "SELECT id, phase, state FROM migration_jobs WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)",
    {"c": ctx.company_id, "id": body.jobId},
  )
  if found.error is not None:
    return _error("MIGRATION_LOOKUP_FAILED", 500, _ACCEPT_FAILED)
  job = found.first
  if job is None:
    return _error("NOT_FOUND", 404, _ACCEPT_FAILED)
  answer = {"data": {"jobId": str(job["id"])}}
  # A repeated click (or a lost response) finds the job already finished.
  if job["state"] == "completed":
    return JSONResponse(answer)
  # A job paused mid-run still has records without an outcome: it is resumed, never accepted, or those records would
  # vanish unseen.
  if job["phase"] != "completed" or job["state"] != "needs_attention":
    return _error("MIGRATION_NOT_ACCEPTABLE", 409, _ACCEPT_FAILED)
  try:
    await service.accept_provider_migration_job(ctx.session, job["id"], ctx.company_id, ctx.user_id)
  except RpcError as error:
    ctx.log.warn("accept_provider_migration_job refused", {"jobId": str(job["id"]), "failure": failure_code(error), "pgCode": error.code})
    return _error("MIGRATION_ACCEPT_FAILED", 409, _ACCEPT_FAILED)
  return JSONResponse(answer)


migration_job_routes = [
  ApiRouteDefinition(method="POST", path="/migration-jobs", handler=create),
  ApiRouteDefinition(method="GET", path="/migration-jobs", handler=read),
  ApiRouteDefinition(method="POST", path="/migration-jobs/run", handler=run),
  ApiRouteDefinition(method="POST", path="/migration-jobs/retry", handler=retry),
  ApiRouteDefinition(method="POST", path="/migration-jobs/accept", handler=accept),
]
