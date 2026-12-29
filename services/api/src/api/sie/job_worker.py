"""The SIE import worker (port of src/lib/import/sie-job-worker.ts): claims a job, runs its phases (prepare, vouchers,
finalize, or undo) step by step under the job's lease until its time is up, and gives it back.

The minute cron (`sie.worker`) owns recovery, independent of the browser; the run a request queues for its own import is
only a head start. Every step is a transaction of its own, so a run that dies loses at most the step it was in."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final
from uuid import UUID, uuid4

import structlog
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import db_message
from api.bookkeeping import engine
from api.bookkeeping.actor_context import CommitActor
from api.bookkeeping.posting_port import record_event
from api.bookkeeping.service import BookkeepingDatabaseError, SIESourceVoucherTakenError
from api.common.dates import today_iso_stockholm
from api.common.js_error import js_trim
from api.common.js_json import js_number, to_js_value
from api.money import to_double
from api.settings import settings
from api.sie import continuity, import_learning, job_contract, service
from api.sie import job_preparation as preparation
from api.sie import job_rpc as rpc
from api.sie.account_mapper import get_mapping_stats
from api.sie.account_sync import build_sie_vat_defaults
from api.sie.import_jobs import SIEJobValidationError
from api.sie.job_contract import is_sie_job_unresolved, sealed_sie_final_ordinals
from api.sie.job_preparation import Job, apply_metadata, job_input, job_step, plain_job, rows_of
from api.sie.notices import legacy_notices
from api.sie.object_balances import opening_balance_split_refused_notice
from api.sie.opening_balance.business_events import sie_import_business_event
from api.sie.result_transfer import book_file_result_transfer, result_transfer_notice
from api.sie.voucher_preparation import compute_voucher_number_ranges

log = structlog.get_logger("sie-job-worker")

BUDGET_MS: Final = 240_000
_MARGIN_MS: Final = 10_000
_SLOW_STEP_MS: Final = 30_000


@dataclass(slots=True)
class FinalizeLearning:
  """What the run that completes an import keeps for the learning after it."""

  completed: bool = False
  vouchers: list[dict[str, Any]] | None = None


def runs_sie_jobs() -> bool:
  return settings.SIE_IMPORT_WORKER_PAUSED != "true"


def _about(job: Mapping[str, Any]) -> dict[str, str]:
  return {"companyId": str(job["company_id"]), "importId": str(job["id"])}


async def get_sie_job(session: AsyncSession, job: Job) -> Job | None:
  """getSIEJob: the job as it is now; None for a legacy import, which has no job."""
  found = await rows_of(session, "SELECT * FROM sie_imports WHERE company_id = :c AND id = :i", job)
  return plain_job(found[0]) if found and found[0]["job_state"] else None


# ── Finalize ─────────────────────────────────────────────────────────


async def carried_forward_continuity(
  session: AsyncSession, job: Job, mappings: Sequence[Mapping[str, Any]]
) -> tuple[list[continuity.OpeningBalanceDifference], bool]:
  """carriedForwardContinuity: where a continuation import's year opens on another balance than the file stated
  (crm#1099), and whether it is the file's #IB that is off. The #UB rows come from the metadata groups: the snapshot's root
  holds none of the file's lists. A failed read of them costs that sentence, not the import."""
  manifest, year_start = job["manifest"], job["fiscal_year_start"]
  if not manifest.get("prior_activity") or not year_start:
    return [], False
  stated = manifest.get("effectiveOpeningBalances")
  differences = await continuity.diagnose_carried_forward_differences(session, job["company_id"], year_start, stated, mappings, job["fiscal_period_id"])
  if not differences:
    return [], False
  try:
    async with session.begin_nested():
      closing = await preparation.read_sie_closing_balances(session, job)
  except Exception as error:
    log.warning("SIE #UB rows unreadable; the opening-balance notice cannot say which side is off", **_about(job), message=db_message(error))
    closing = []
  opening = continuity.stored_opening_balances(stated)
  return differences, continuity.books_match_file_previous_year(differences, opening=opening, closing=closing, mappings=mappings)


async def _apply_batches(
  session: AsyncSession, job: Job, completed: set[int], kind: str, first: int, rows: Sequence[Mapping[str, Any]], deadline: float, unique: str | None = None
) -> bool:
  """The rows in steps of 100, but for the steps already made; False when the time is up. `unique`: the last row per value
  of that key within a step."""
  for n in range(0, len(rows), preparation.STEP_ROWS):
    if job_contract.now_ms() > deadline:
      return False
    number = first + n // preparation.STEP_ROWS
    if number not in completed:
      batch = rows[n : n + preparation.STEP_ROWS]
      await apply_metadata(session, job, kind, number, list({row[unique]: row for row in batch}.values()) if unique else batch)
  return True


async def _apply_final_metadata(
  session: AsyncSession, job: Job, options: Mapping[str, Any], mappings: Sequence[Mapping[str, Any]], *, appending: bool, deadline: float
) -> bool:
  """The mappings remembered for the next import, the source's account names and the reviewed VAT defaults. An append books
  the file's new vouchers and nothing else: the defaults stay the base import's."""
  receipts = await rows_of(
    session,
    """SELECT chunk_no FROM sie_import_chunks WHERE company_id = :c AND import_id = :i AND phase = 'prepare' AND state = 'completed'
         AND chunk_no >= 40000 AND chunk_no < 80000""",
    job,
  )
  completed = {row["chunk_no"] for row in receipts}
  remembered = [
    {
      "source_account": mapping["sourceAccount"],
      "source_name": mapping["sourceName"],
      "target_account": mapping["targetAccount"],
      "confidence": mapping["confidence"],
      "match_type": mapping["matchType"],
    }
    for mapping in mappings
  ]
  if not await _apply_batches(session, job, completed, "mappings", preparation.MAPPINGS, remembered, deadline, "source_account"):
    return False
  if options.get("updateAccountNames") is not False:
    named = {
      mapping["targetAccount"]: name
      for mapping in mappings
      if mapping["sourceAccount"] == mapping["targetAccount"] and (name := js_trim(mapping["sourceName"]))
    }
    names = [{"account_number": number, "name": name} for number, name in named.items()]
    if not await _apply_batches(session, job, completed, "account_names", preparation.NAMES, names, deadline):
      return False
  defaults = [] if appending else [{"account_number": number, **value} for number, value in build_sie_vat_defaults(mappings).items()]
  return await _apply_batches(session, job, completed, "vat_defaults", preparation.VAT_DEFAULTS, defaults, deadline)


async def finalize(session: AsyncSession, job: Job, deadline: float, learning: FinalizeLearning) -> bool:
  """Book the job's own verifikat (the IB, the migration adjustment), apply the register changes, and complete the job with
  its result and documentation. False when the time is up; the next run skips the steps that have a receipt."""
  given = job_input(job)
  options, mappings = given["options"], given["mappings"]
  appending = options.get("onExistingPeriod") == "append"
  chunks = await rows_of(
    session, "SELECT chunk_no, state FROM sie_import_chunks WHERE company_id = :c AND import_id = :i AND phase = 'finalize' ORDER BY chunk_no", job
  )
  for chunk in chunks:
    if job_contract.now_ms() > deadline:
      return False
    if chunk["state"] != "completed":
      await engine.commit_sie_import_chunk(session, job, chunk["chunk_no"], "finalize")
      await session.commit()
  if not await _apply_final_metadata(session, job, options, mappings, appending=appending, deadline=deadline):
    return False

  receipts = await rows_of(
    session,
    """SELECT phase, chunk_no, result FROM sie_import_chunks WHERE company_id = :c AND import_id = :i AND state = 'completed'
        ORDER BY phase, chunk_no""",
    job,
  )
  entries: list[dict[str, Any]] = [entry for row in receipts if row["phase"] in ("vouchers", "finalize") for entry in row["result"]["inserted_entries"]]
  prepared = [row for row in receipts if row["phase"] == "prepare"]
  if options.get("markImportedNoDocRequired"):
    ids = [{"id": entry["id"]} for entry in entries if entry["sourceType"] == "import"]
    done = {row["chunk_no"] for row in prepared}
    if not await _apply_batches(session, job, done, "no_documents", preparation.NO_DOCUMENTS, ids, deadline):
      return False
  if job_contract.now_ms() > deadline:
    return False

  snapshot = await preparation.read_checkpoint(session, job, preparation.SNAPSHOT)
  if snapshot is None:
    raise RuntimeError("SIE source manifest missing")
  result, documentation = await _result_of(session, job, snapshot["parsed"], options, mappings, entries, prepared, appending=appending)
  is_import = (job.get("job_kind") or "import") == "import"
  if is_import:
    # Read before the completion, which deletes the source vouchers.
    try:
      async with session.begin_nested():
        source = await preparation.read_sie_source_vouchers(session, job, snapshot["voucherGroups"])
      learning.vouchers = import_learning.vouchers_for_learning(source, mappings)
    except Exception as error:
      log.warning("SIE source vouchers unreadable; no templates are learned from this import", **_about(job), message=db_message(error))
    # The job's one business event: once every verifikat is posted, and before the completion, so that a completed import
    # always has it. Idempotent per job.
    event = sie_import_business_event(job["id"], job["file_hash"], len(entries), today_iso_stockholm())
    await record_event(session, job["company_id"], actor=commit_actor_of(job), event=event)
    await session.commit()
  await job_step(session, job, rpc.complete_sie_import_job, result, documentation)
  learning.completed = True
  return True


_LISTED: Final = 200
"""How many ids, renames and numbers the stored result names: the chunk receipts hold them all."""


async def _result_of(
  session: AsyncSession,
  job: Job,
  parsed: Mapping[str, Any],
  options: Mapping[str, Any],
  mappings: Sequence[Mapping[str, Any]],
  entries: Sequence[Mapping[str, Any]],
  prepared: Sequence[Mapping[str, Any]],
  *,
  appending: bool,
) -> tuple[dict[str, Any], dict[str, Any]]:
  """The import's result and its behandlingshistorik (the MigrationDocumentation) to complete the job with."""
  manifest, stats = job["manifest"], parsed["stats"]
  skipped = manifest["skippedCounts"]
  renames = [rename for row in prepared if preparation.NAMES <= row["chunk_no"] < preparation.NO_DOCUMENTS for rename in row["result"].get("renamed") or []]
  accounts_created = sum(row["result"].get("created") or 0 for row in prepared if row["chunk_no"] < preparation.DIMENSIONS)
  opening = [entry for entry in entries if entry["sourceType"] == "opening_balance"]
  if len(opening) > 1:
    raise SIEJobValidationError("Importen innehåller flera ingående balansverifikationer. Granska och ångra importen.")
  adjustment_ordinal = sealed_sie_final_ordinals(manifest)["adjustment"]
  adjustment = next((entry for entry in entries if entry["sourceOrdinal"] == adjustment_ordinal), None)
  adjusted_accounts = manifest.get("migrationAdjustmentAccounts") or 0

  warnings: list[str] = [*(manifest.get("preparationWarnings") or [])]
  if skipped["total"]:
    warnings.append(f"{skipped['total']} verifikationer hoppades över. Behandlingshistoriken anger varje verifikation och orsak.")
  rounding = Decimal(str(manifest.get("openingBalanceRounding") or 0))
  # A job sealed before the manifest named the account booked the difference on 2099.
  difference_account = manifest.get("openingBalanceDifferenceAccount") or "2099"
  if abs(to_double(rounding)) > 0.01:
    warnings.append(f"Ingående balanser justerades med {js_number(to_double(rounding))} SEK på konto {difference_account}.")
  notices = legacy_notices(warnings)
  if refusal := manifest.get("openingBalanceSplitRefused"):
    told, notice = opening_balance_split_refused_notice(refusal)
    warnings.append(told)
    notices.append(notice)

  is_import = (job.get("job_kind") or "import") == "import"
  diagnoses = is_import and not appending
  untransferred = import_learning.UntransferredDiagnosis()
  carried: list[continuity.OpeningBalanceDifference] = []
  file_opening_off = False
  if diagnoses:
    untransferred = await import_learning.diagnose_untransferred_results(session, job["company_id"], job["fiscal_year_start"])
    carried, file_opening_off = await carried_forward_continuity(session, job, mappings)
  warnings += untransferred.warnings
  notices += untransferred.notices
  # Last year's result still on the result account where the file's #IB has moved it: the year-end's omföring is booked for
  # the submitter and told, instead of a difference to reconcile.
  transfer = None
  if carried:
    submitter = commit_actor_of(job)
    transfer = await book_file_result_transfer(
      session, company_id=job["company_id"], fiscal_period_id=job["fiscal_period_id"], user_id=job["user_id"], actor=submitter, differences=carried
    )
    await session.commit()
  if transfer:
    told, notice = result_transfer_notice(transfer)
    warnings.append(told)
    notices.append(notice)
  ib_differences = [] if transfer else carried
  year_start, year_end = job["fiscal_year_start"], stats.get("fiscalYearEnd")
  # An ended year whose file held no vouchers is missing its bookkeeping.
  empty_year = diagnoses and stats["totalVouchers"] == 0 and year_start and year_end and year_end < today_iso_stockholm()
  told_warnings, told_notices = continuity.continuity_notices(
    ib_differences, file_opening_off=file_opening_off, no_vouchers={"from": year_start, "to": year_end} if empty_year else None
  )
  warnings += told_warnings
  notices += told_notices

  voucher_map = [{"sourceId": entry["sourceId"], "series": entry["series"], "targetNumber": entry["voucherNumber"]} for entry in entries]
  header, mapped = parsed["header"], get_mapping_stats(mappings)
  fiscal_year = {"start": stats.get("fiscalYearStart"), "end": year_end}
  documentation = {
    "sourceSystem": header.get("program"),
    "sourceVersion": header.get("programVersion"),
    "sieType": header.get("sieType"),
    "generatedDate": header.get("generatedDate"),
    "fiscalYear": fiscal_year,
    "importedAt": to_js_value(datetime.now(UTC)),
    "importedBy": job["user_id"],
    "accountMappings": {key: mapped[key] for key in ("total", "exact", "basRange", "manual", "unmapped")},
    "accountRenames": renames[:_LISTED],
    "vouchers": {
      "total": stats["totalVouchers"],
      "imported": manifest["preparedEntries"],
      "skippedEmpty": skipped["empty"],
      "skippedSingleLine": skipped["singleLine"],
      "skippedUnbalanced": skipped["unbalanced"],
      "skippedUnmapped": skipped["unmapped"],
    },
    "openingBalanceRounding": rounding or None,
    "migrationAdjustment": {"created": adjustment is not None, "entryId": adjustment["id"] if adjustment else None, "deltaAccounts": adjusted_accounts},
    **({"resultTransfer": transfer} if transfer else {}),
    "voucherSeriesUsed": list(dict.fromkeys(entry["series"] for entry in entries)),
    "voucherNumberRanges": compute_voucher_number_ranges(voucher_map),
    "voucherNumberMapping": voucher_map[:_LISTED],
    "accountRenamesTruncated": len(renames) > _LISTED,
    "voucherNumberMappingTruncated": len(entries) > _LISTED,
    "entryManifest": {"table": "sie_import_chunks", "importId": job["id"]},
  }
  details: dict[str, Any] = {
    "fiscalYear": fiscal_year,
    "skippedVouchers": skipped,
    "migrationAdjustment": {"created": adjustment is not None, "accountsAdjusted": adjusted_accounts},
    "retriedBatches": 0,
    "failedBatches": 0,
  }
  if manifest.get("prior_activity") and options["importOpeningBalances"]:
    details["openingBalanceSkipped"] = "prior_activity"
  if ib_differences:
    details["openingBalanceDifferences"] = ib_differences[:_LISTED]
  if transfer:
    details["resultTransfer"] = transfer
  if untransferred.results:
    details["untransferredResults"] = untransferred.results
  if appending and job.get("base_import_id"):
    details["append"] = {"baseImportId": job["base_import_id"], **(manifest.get("appendCounts") or {}), "added": len(entries)}
  result = {
    "success": True,
    "importId": job["id"],
    "fiscalPeriodId": job["fiscal_period_id"],
    "openingBalanceEntryId": opening[0]["id"] if opening else None,
    "journalEntriesCreated": len(entries),
    "journalEntryIds": [entry["id"] for entry in entries[:_LISTED]],
    "journalEntryIdsTruncated": len(entries) > _LISTED,
    "errors": [],
    "warnings": warnings,
    "notices": notices,
    "accountsCreated": accounts_created,
    "accountsRenamed": len(renames),
    "details": details,
  }
  return result, documentation


_COMMIT_ACTOR_TYPES: Final = frozenset({"user", "api_key", "mcp_oauth", "cron", "system", "agent_chat", "service_account"})


def commit_actor_of(job: Mapping[str, Any]) -> CommitActor | None:
  """sieJobCommitActor: who submitted the job, as its verifikat record it (the manifest's commit_actor), or None. The
  worker's own scope is a cron's."""
  sealed = job["manifest"].get("commit_actor")
  if not isinstance(sealed, dict) or sealed.get("type") not in _COMMIT_ACTOR_TYPES:
    return None
  label = sealed.get("label")
  return CommitActor(type=sealed["type"], label=label if isinstance(label, str) else None, user_id=str(job["user_id"]))


# ── Jobs that do not move ────────────────────────────────────────────

RECLAIM_ALERT_ATTEMPTS: Final = 20
"""SIE_RECLAIM_ALERT_ATTEMPTS: claims of one job from which it counts as looping. The failure count and the stall sweep stop
a job that makes no progress; this finds the one that moves a little on every claim and never finishes."""


def sie_reclaim_alert_attempts(job: Mapping[str, Any]) -> int:
  """sieReclaimAlertAttempts: one claim more per 25 voucher chunks, twice what a large year needs (about 50 a claim). A
  duplicate repair counts its items in chunks_total, so it keeps the flat number."""
  if (job.get("job_kind") or "import") != "import":
    return RECLAIM_ALERT_ATTEMPTS
  return RECLAIM_ALERT_ATTEMPTS + max(job.get("chunks_total") or 0, 0) // 25


MIN_CLAIM_BUDGET_MS: Final = 30_000
"""Least time left for claiming a further job: one claimed with no time to run yields without progress, which the stall
sweep would count as the job's failure."""


def _stalled_job_message(job: Mapping[str, Any]) -> str:
  if job["reason"] == "actor_not_member":
    return "SIE job actor can no longer write in the company; the job is stopped"
  if job["outcome"] == "retrying":
    return "SIE job run ended without progress; counted as a failure"
  return "SIE job kept ending without progress; the job is stopped"


async def sweep_stalled_sie_jobs(session: AsyncSession) -> list[dict[str, Any]]:
  """sweepStalledSIEJobs (accounted#115): count every job whose last run ended without moving it, stop the ones whose actor
  can no longer write, and log each. Before the cron's claims, since a claim replaces the mark a stall is judged against.
  Never raises: without the sweep the claims run as they did."""
  try:
    stalled = await rpc.sweep_stalled_sie_import_jobs(session)
    await session.commit()
  except Exception as error:
    await session.rollback()
    log.exception("SIE stall sweep failed; stalled jobs are judged on the next run", error=db_message(error))
    return []
  for job in stalled:
    log.error(_stalled_job_message(job), alert=True, **{key: str(value) if isinstance(value, UUID) else value for key, value in job.items()})
  return stalled


def report_repeated_reclaim(job: Mapping[str, Any]) -> None:
  """reportRepeatedReclaim: log a job that keeps being claimed without finishing."""
  if job["job_attempt"] < sie_reclaim_alert_attempts(job):
    return
  log.error(
    "SIE job reclaimed repeatedly without finishing",
    alert=True,
    **_about(job),
    state=job["job_state"],
    phase=job["job_phase"],
    attempt=job["job_attempt"],
    consecutiveFailures=job["consecutive_failures"],
    chunksDone=job["chunks_done"],
    chunksTotal=job["chunks_total"],
  )


# ── After the import ─────────────────────────────────────────────────

AFTER_COMPLETION_GRACE_MS: Final = 40_000
"""How long after the run's deadline the learning may still work."""
AFTER_COMPLETION_MIN_MS: Final = 30_000
"""Neither step after the completion starts with less time than this left to it."""


async def finish_completed_sie_import(session: AsyncSession, job: Job, learning: FinalizeLearning, deadline: float) -> tuple[bool, bool]:
  """finishCompletedSIEImport: `(learned, swept)`. The learning first: the file's vouchers exist only in the run that
  completed the job, so a skipped one is lost, and reported. Then the sweep that matches bank rows with the new verifikat
  (issue #2835), which the cron runs later for an import without a receipt."""
  learned = swept = False
  if learning.completed:
    learn_until = deadline + AFTER_COMPLETION_GRACE_MS
    if learn_until - job_contract.now_ms() < AFTER_COMPLETION_MIN_MS:
      vouchers = len(learning.vouchers or [])
      log.error("SIE import learning skipped: the run was out of time, and nothing runs it later", alert=True, **_about(job), vouchers=vouchers)
    else:
      await import_learning.learn_from_completed_sie_import(session, job, learning.vouchers or [], learn_until)
      learned = True
  if job["job_state"] == "completed":
    if deadline - job_contract.now_ms() < AFTER_COMPLETION_MIN_MS:
      log.info("post-import bank sweep left to the next cron run", **_about(job))
    else:
      await service.sweep_bank_rows_after_sie_import(session, job)
      await session.commit()
      swept = True
  return learned, swept


# ── The run ──────────────────────────────────────────────────────────

_LOST_LEASE: Final = "SIE worker lease or attempt is stale"


def _is_lost_lease(error: Exception) -> bool:
  """lock_sie_execution's refusal of a run that no longer holds its job. The engine passes it on without its SQLSTATE, so
  the sentence is what names it."""
  return (error.cause if isinstance(error, BookkeepingDatabaseError) else str(error)) == _LOST_LEASE


def taken_source_voucher_reason(error: SIESourceVoucherTakenError) -> str:
  """takenSourceVoucherReason: the sentence for the person. The stop adds what became of the job."""
  voucher = f"Verifikation {error.voucherRef}" if error.voucherRef else "En verifikation"
  return (
    f"{voucher} har samma serie och nummer som en annan verifikation i räkenskapsåret, i filen eller redan bokförd. "
    + "Två verifikationer kan inte ha samma serie och nummer i ett räkenskapsår, så importen har stoppats."
  )


async def _record_failure(session: AsyncSession, job: Job, error: Exception) -> None:
  """What a failed step does to the job. A refusal no retry can pass ends it: a taken source voucher stops it (failed when
  it booked nothing, otherwise paused for Ångra), and a file no job can be prepared from fails it. Anything else is
  counted, and the job retried."""
  reason = db_message(error) if isinstance(error, DBAPIError) else str(error)
  about = {"alert": True, **_about(job), "phase": job["job_phase"], "error": reason}
  if isinstance(error, SIESourceVoucherTakenError):
    log.error("SIE voucher chunk refused: a voucher has the source series and number of another verifikat of its year", **about, voucherRef=error.voucherRef)
  else:
    log.error("SIE job requires recovery", exc_info=error, **about)
  try:
    if isinstance(error, SIESourceVoucherTakenError):
      await job_step(session, job, rpc.stop_sie_import_job, taken_source_voucher_reason(error))
    elif isinstance(error, SIEJobValidationError) and job["job_phase"] == "prepare":
      await job_step(session, job, rpc.fail_sie_preparation, reason)
    else:
      # Queues behind a write still in flight, and keeps its receipt.
      await job_step(session, job, rpc.record_sie_job_failure, reason)
  except Exception as refused:
    # A dead connection or another owner is no signal to undo anything: the stored lease and receipts decide.
    await session.rollback()
    log.exception("SIE recovery recording failed; lease takeover required", importId=str(job["id"]), error=db_message(refused))


async def _run_step(session: AsyncSession, job: Job, deadline: float, learning: FinalizeLearning) -> int | None:
  """One step of the job's phase: the chunks it wrote (0 or 1), or None when the time was up."""
  phase = job["job_phase"]
  if phase == "prepare":
    if settings.SIE_IMPORT_CHUNK_AUDIT == "true" and not job["manifest"].get("auditMode"):
      await job_step(session, job, rpc.set_sie_import_audit_mode, "chunk")
      job |= {"audit_mode": "chunk", "manifest": {**job["manifest"], "auditMode": "chunk"}}
    return 0 if await service.prepare_sie_job(session, job, deadline) else None
  if phase == "finalize":
    return 0 if await finalize(session, job, deadline, learning) else None
  if phase == "undo":
    await engine.reverse_sie_import_chunk(session, job)
  else:
    await engine.commit_sie_import_chunk(session, job, job["chunks_done"], "vouchers")
  await session.commit()
  return 1


async def run_sie_worker(session: AsyncSession, *, import_id: str | None = None, budget_ms: float = BUDGET_MS) -> dict[str, int]:
  """runSIEWorker: run due jobs, or `import_id` alone, until the time is up: `{jobs, chunks}`."""
  jobs = chunks = 0
  if not runs_sie_jobs():
    return {"jobs": jobs, "chunks": chunks}
  deadline = job_contract.now_ms() + min(budget_ms, BUDGET_MS) - _MARGIN_MS
  worker = str(uuid4())
  if import_id is None:
    await sweep_stalled_sie_jobs(session)
  while job_contract.now_ms() < deadline and runs_sie_jobs():
    if jobs and deadline - job_contract.now_ms() < MIN_CLAIM_BUDGET_MS:
      break
    claimed = await rpc.claim_sie_import_job(session, worker, import_id)
    await session.commit()
    if claimed is None:
      break
    job = plain_job(claimed)
    report_repeated_reclaim(job)
    learning = FinalizeLearning()
    jobs += 1
    try:
      while job_contract.now_ms() < deadline and runs_sie_jobs() and is_sie_job_unresolved(job["job_state"]):
        started, phase = job_contract.now_ms(), job["job_phase"]
        written = await _run_step(session, job, deadline, learning)
        if written is None:
          break
        chunks += written
        duration = job_contract.now_ms() - started
        if duration > _SLOW_STEP_MS:
          log.warning("SIE slow job step", alert=True, **_about(job), phase=phase, durationMs=duration)
        current = await get_sie_job(session, job)
        if current is None:
          raise RuntimeError("SIE execution disappeared")
        job = current
        if job["worker_id"] != worker:
          break
      if is_sie_job_unresolved(job["job_state"]) and job["worker_id"] == worker:
        await job_step(session, job, rpc.yield_sie_import_job)
      await finish_completed_sie_import(session, job, learning, deadline)
    except Exception as error:
      await session.rollback()
      if _is_lost_lease(error):
        # A hand-over, not a failure: the run that holds the lease carries the job on, and recording one would be refused
        # the same way.
        log.warning("SIE worker lost the job lease; the run that holds it carries the job on", **_about(job), phase=job["job_phase"])
      else:
        await _record_failure(session, job, error)
    if import_id is not None:
      break
  return {"jobs": jobs, "chunks": chunks}
