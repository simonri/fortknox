"""An SIE file handed over for import: checked, archived and admitted as a job (submitSIEJob, appendJobOptions,
sieAppendRefusalError and acceptsSIEJobs of src/lib/import/sie-jobs.ts)."""

import hashlib
from collections.abc import Mapping
from typing import Any, Final
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt
from api.bookkeeping.actor_context import get_actor
from api.bookkeeping.journal_rpc import RpcError
from api.common.api_schemas.sie import SIEJobMappingsSchema, SIEJobOptionsSchema
from api.common.file_storage import file_storage
from api.common.js_error import js_trim
from api.common.user_facing import user_facing
from api.common.zod import safe_parse, zod_output
from api.companies.org_number import check_source_org_number
from api.settings import settings
from api.sie import service
from api.sie.append import SIEAppendRefusal, plan_sie_append
from api.sie.arrival import SIEArchivedOriginal, SIEArrivalDoor, app_sie_arrival_door, record_sie_import_arrival
from api.sie.fiscal_year import resolve_sie_fiscal_year
from api.sie.import_fiscal_year import ensure_sie_fiscal_period
from api.sie.import_jobs import SIEImportSource, SIEJobValidationError, job_database_error, name_live_corrections, sie_import_commit_actor
from api.sie.import_lookup import calculate_file_hash
from api.sie.intake import SIE_FILES_BUCKET, SIERequestFile
from api.sie.job_contract import FILE_BYTES, SIE_JOB_VERSION, json_bytes
from api.sie.job_validation import validate_sie_job_input
from api.sie.used_accounts import only_used_sie_mappings
from api.sie.voucher_only import is_voucher_only_sie

type JobRow = dict[str, Any]

NO_MATCHING_FISCAL_YEAR: Final = "Inget matchande räkenskapsår hittades."
"""NO_MATCHING_FISCAL_YEAR of src/lib/import/sie-admission.ts: createFiscalPeriod is off and no year has the file's dates."""

_INPUT_BYTES: Final = 900_000


def accepts_sie_jobs() -> bool:
  """acceptsSIEJobs: whether new imports are admitted. Hosted, only while SIE_IMPORT_JOBS is "true", the kill switch; an
  install of one's own admits them unless it is "false"."""
  flag = settings.SIE_IMPORT_JOBS
  return flag != "false" if settings.is_self_hosted() else flag == "true"


def _admission_refusal() -> str:
  """Whoever runs the install can change the setting, so they are told its name; a hosted user only that it will pass."""
  if not settings.is_self_hosted():
    return "Nya SIE-importer är tillfälligt pausade. Pågående importer fortsätter."
  return (
    "SIE-importen är avstängd på den här installationen: FORTKNOX_SIE_IMPORT_JOBS=false i appens miljö (.env). "
    + "Ta bort raden eller sätt FORTKNOX_SIE_IMPORT_JOBS=true och starta om appen. Pågående importer fortsätter."
  )


def sie_append_refusal_error(refusal: SIEAppendRefusal) -> SIEJobValidationError:
  """An append's refusal as every door answers it: the planner's sentence names the vouchers, so it is the message."""
  return user_facing(SIEJobValidationError(refusal.message, refusal.code, refusal.details), refusal.code)


def append_job_options(options: Mapping[str, Any], parsed: Mapping[str, Any]) -> dict[str, Any]:
  """appendJobOptions: the options an append seals, the same for an identical retry whatever the door sent. It only books
  vouchers: no year, no IB and no account names. `voucherSeries`, where a voucher without a series goes (crm#1751), is
  kept only when it changes what is booked: B is the job's own fallback."""
  kept = {key: value for key, value in options.items() if key not in ("supersedesImportId", "voucherSeries", "openingBalanceSeries")}
  series = options.get("voucherSeries")
  if series and series != "B" and any(not js_trim(voucher["series"] or "") for voucher in parsed["vouchers"]):
    kept["voucherSeries"] = series
  return {
    **kept,
    "onExistingPeriod": "append",
    "createFiscalPeriod": False,
    "importOpeningBalances": False,
    "importTransactions": True,
    "updateAccountNames": False,
  }


async def _archive(path: str, content: bytes, mime: str, refusal: str) -> None:
  """Keep `content` at `path`, whose name is its hash. An object already there is never overwritten: it is either this very
  file, a safe retry, or refused."""
  key = f"{SIE_FILES_BUCKET}/{path}"
  try:
    stored = await file_storage().get(key)
    if stored is None:
      await file_storage().put(key, content, mime)
      return
  except Exception:
    raise RuntimeError(refusal) from None
  if hashlib.sha256(stored).digest() != hashlib.sha256(content).digest():
    raise RuntimeError(refusal)


async def _containing_period(session: AsyncSession, company_id: UUID, start: str, end: str) -> str:
  found = await attempt(
    session,
    "SELECT id FROM fiscal_periods WHERE company_id = :c AND period_start <= CAST(CAST(:start AS text) AS date) "
    + "AND period_end >= CAST(CAST(:end AS text) AS date) LIMIT 2",
    {"c": company_id, "start": start, "end": end},
  )
  if found.error is not None or len(found.rows) != 1:
    raise SIEJobValidationError(NO_MATCHING_FISCAL_YEAR)
  return str(found.rows[0]["id"])


async def _undone_predecessor(session: AsyncSession, company_id: UUID, period_id: str) -> str | None:
  found = await attempt(
    session,
    "SELECT id FROM sie_imports WHERE company_id = :c AND fiscal_period_id = CAST(CAST(:p AS text) AS uuid) AND job_kind = 'import' "
    + "AND job_state = 'undone' ORDER BY created_at DESC LIMIT 1",
    {"c": company_id, "p": period_id},
  )
  if found.error is not None:
    raise found.error
  return str(found.first["id"]) if found.first else None


async def submit_sie_job(
  session: AsyncSession,
  company_id: UUID,
  user_id: UUID,
  content: str,
  mappings: list[dict[str, Any]],
  options: dict[str, Any],
  original_file: SIERequestFile | None = None,
  source: SIEImportSource = "sie_file",
  arrival: SIEArrivalDoor | None = None,
) -> JobRow:
  """submitSIEJob: the sie_imports row of the admitted job. The file is archived before the job is. `arrival` is the door it
  came through, the app's when left out."""
  if not accepts_sie_jobs():
    raise SIEJobValidationError(_admission_refusal())
  checked_options, checked_mappings = safe_parse(SIEJobOptionsSchema, options), safe_parse(SIEJobMappingsSchema, mappings)
  if checked_options.data is None or checked_mappings.data is None:
    raise SIEJobValidationError("Importinställningarna eller kontomappningen är ogiltiga.")
  options = {**zod_output(checked_options.data), "filename": options["filename"]}
  confirmed_org_number = options.pop("confirmOrgNumberMismatch", False)
  mappings = zod_output(checked_mappings.data)
  parsed = service.parse_sie_file(content)
  stats = parsed["stats"]
  # Decided before the input is sealed, so that every resumed run reads the same mappings (#63).
  if options.get("onlyUsedAccounts"):
    mappings = only_used_sie_mappings(parsed, mappings)
  on_existing = options["onExistingPeriod"]
  # A replacement by a file of nothing but verifikat would drop every verifikat it lacks (crm#1049).
  if on_existing == "replace" and is_voucher_only_sie(parsed):
    raise SIEJobValidationError(
      "SIE-filen innehåller bara verifikationer och kan inte ersätta räkenskapsårets import.",
      "SIE_IMPORT_VOUCHERS_ONLY_FILE",
      {
        "existing_import_id": options.get("supersedesImportId"),
        "fiscal_year_start": stats["fiscalYearStart"],
        "fiscal_year_end": stats["fiscalYearEnd"],
        "vouchers": len(parsed["vouchers"]),
      },
    )
  await resolve_sie_fiscal_year(session, company_id, parsed)
  if on_existing == "append":
    options = append_job_options(options, parsed)
  else:
    options = {key: value for key, value in options.items() if key not in ("includePossibleDuplicates", "seriesMap")}
  validate_sie_job_input(content, parsed, mappings, options)
  # Every door passes here, so another organisation's books are stopped here. An ombildning or a company registered under
  # the wrong number is legitimate, so the user can confirm.
  org = await check_source_org_number(session, company_id, parsed["header"].get("orgNumber"))
  if org.mismatch and not confirmed_org_number:
    raise SIEJobValidationError(
      f"SIE-filen gäller organisationsnummer {org.file_org_number}, inte företagets ({org.company_org_number}).",
      "SIE_IMPORT_ORG_NUMBER_MISMATCH",
      {"file_org_number": org.file_org_number, "company_org_number": org.company_org_number, "file_company_name": parsed["header"].get("companyName")},
    )
  # Refused before anything is archived or queued. The job plans again, group by group, and books what that plan keeps.
  plan = await plan_sie_append(session, company_id, parsed, mappings, options) if on_existing == "append" else None
  if plan is not None and plan.refusal is not None:
    raise sie_append_refusal_error(plan.refusal)

  digest = calculate_file_hash(content)
  start, end = stats["fiscalYearStart"], stats["fiscalYearEnd"]
  job_input = {"version": SIE_JOB_VERSION, "sourceHash": digest, "mappings": mappings, "options": options, "fiscalYear": {"start": start, "end": end}}
  if json_bytes(job_input) > _INPUT_BYTES:
    raise SIEJobValidationError("Kontomappningen är för stor. Dela upp importen.")
  data = content.encode("utf-8", "replace")
  path = f"{company_id}/sie-jobs/{digest}.se"
  await _archive(path, data, "text/plain", "SIE-filen kunde inte arkiveras.")
  original = SIEArchivedOriginal("provided_text", path, digest, len(data), "text/plain")
  described: dict[str, Any] = {}
  if original_file is not None:
    raw = original_file.content
    if len(raw) > FILE_BYTES:
      raise SIEJobValidationError("SIE-filen är större än 50 MB.")
    raw_digest = hashlib.sha256(raw).hexdigest()
    original = SIEArchivedOriginal("original_bytes", f"{company_id}/sie-originals/{raw_digest}.se", raw_digest, len(raw), original_file.content_type)
    await _archive(original.path, raw, original.mime, "SIE-originalet kunde inte arkiveras.")
    described = {"bytes": original.size, "filename": original_file.name}

  if plan is not None and plan.fiscal_period_id is not None:
    period_id = plan.fiscal_period_id
  elif options["createFiscalPeriod"]:
    period_id = await ensure_sie_fiscal_period(session, company_id, start, end)
  else:
    period_id = await _containing_period(session, company_id, start, end)
  supersedes = options.get("supersedesImportId")
  if on_existing == "replace" and not supersedes:
    raise SIEJobValidationError("Välj den import som ska ersättas. Granska importhistoriken och försök igen.")

  # The file's #ORGNR as written and who submitted it are kept beside the input, which an identical retry must match.
  commit_actor = sie_import_commit_actor(get_actor(), source)
  manifest = {
    "input": job_input,
    "file_storage_path": path,
    "originalSource": {"format": original.format, "path": original.path, "sha256": original.sha256, **described, "orgNumber": org.file_org_number},
    **({"commit_actor": commit_actor} if commit_actor else {}),
  }
  admitted = (session, company_id, user_id, UUID(period_id), options["filename"], digest)
  replaced = supersedes if on_existing == "replace" else None
  try:
    if plan is not None:
      job = await service.start_sie_append_job(*admitted, {**manifest, "source_program": parsed["header"].get("program")}, plan.base_import_id)
    elif replaced is not None:
      job = await service.replace_sie_import_job(*admitted, manifest, replaced)
    else:
      predecessor = await _undone_predecessor(session, company_id, period_id)
      job = await service.start_sie_import_job(*admitted, manifest, UUID(predecessor) if predecessor else None)
  except RpcError as error:
    # Without a cause: the envelope would read the RPC's own SQLSTATE from it instead of the application code.
    raise await name_live_corrections(job_database_error(error.message, error.code), session, company_id, replaced, "replace") from None
  await record_sie_import_arrival(
    session,
    company_id,
    job["id"],
    filename=options["filename"],
    file_hash=digest,
    fiscal_year=job_input["fiscalYear"],
    original=original,
    door=arrival or app_sie_arrival_door(user_id),
  )
  return job
