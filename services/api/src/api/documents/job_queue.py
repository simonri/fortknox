"""Arkiv phase 3: the document pipeline as a queue (port of src/lib/documents/jobs/queue.ts; enqueueDocumentJob was
ported early by documents.api.01 into api.documents.service).

An upload queues a read job and returns; the worker cron claims due jobs (SKIP LOCKED, so overlapping ticks never run a
job twice) and runs read, classify, extract and derive, each step queueing the next. A failed step retries with
backoff until max_attempts and keeps its last error.

The claim, the steps and the settles run in the caller's session, where each was its own PostgREST call in the TS. The
cron hands its commit in, so the claim and every settle are committed as they happen; the pipeline route's single step
stays in the request's transaction. A step runs in a savepoint: a database error inside it is rolled back to the
savepoint so the settle that follows still lands, while a step that fails on an outcome (an error the step reported,
not one the database raised) keeps what it wrote, as the TS did (DECISIONS, documents.api.03).
"""

import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.exc import DBAPIError

from api.ai.call_limit import is_run_deadline_cut
from api.arkiv import service as arkiv
from api.common.js_error import database_error_fields, js_slice
from api.common.logger import create_logger
from api.documents import repository
from api.documents import service as documents_service
from api.documents.classify.classify import SCHEMA_MISMATCH, SCHEMA_MISS_RESULT, CompanyIdentity, classify_document, load_company_identity
from api.documents.extract.store import extract_document
from api.documents.job_hold import job_has_attempts_left
from api.documents.locked_period import is_period_lock_refusal
from api.documents.preview import documents_bucket, ensure_preview
from api.documents.read import lanes, store
from api.documents.read.image import HEIC_MIME_TYPES
from api.documents.read.types import PROVIDER_UNAVAILABLE, READ_GAVE_UP, READER_UNAVAILABLE, UNAVAILABLE_IN_A_ROW, outage_backoff_minutes

log = create_logger("documents/jobs")

# ClaimedJob: `{id, company_id, document_id, kind, attempts}`. RunSummary: `{claimed, done, failed}`.
type ClaimedJob = dict[str, Any]
type Clock = Callable[[], float]


def _date_now() -> float:
  """Date.now(): milliseconds since the epoch."""
  return time.time() * 1000


def _db_message(err: Exception) -> str:
  """`error.message`: the server's message for a database error (PostgREST's), the exception's own text otherwise."""
  fields = database_error_fields(err) if isinstance(err, DBAPIError) else None
  return fields["message"] if fields else str(err)


async def enqueue_missing_extractions(session: Any, limit: int) -> int:
  """Queue extract jobs for admitted documents of the brain rollout that never had one. Returns how many were
  queued."""
  rollout = arkiv.arkiv_brain_rollout()
  if rollout != "all" and len(rollout) == 0:
    return 0
  try:
    async with session.begin_nested():
      return await repository.enqueue_missing_document_extractions(session, None if rollout == "all" else list(rollout), limit)
  except Exception as err:
    raise RuntimeError(f"extraction backfill failed: {_db_message(err)}") from err


async def _claim(session: Any, claim: Any) -> list[ClaimedJob]:
  try:
    async with session.begin_nested():
      return await claim()
  except Exception as err:
    raise RuntimeError(f"claim failed: {_db_message(err)}") from err


async def run_document_jobs(
  session: Any, *, worker: str, deadline_at: float, now: Clock | None = None, commit: Callable[[], Awaitable[None]] | None = None
) -> dict[str, int]:
  """Claims due jobs one at a time and runs each until none is due, starting none at or after `deadline_at` (epoch ms):
  the time is the run's limit, not a count. A job is claimed only when it is about to run: the batch used to be claimed
  up front, so a run that was killed left the jobs it never started marked running, each with an attempt spent, for the
  ten minutes before another worker may take them over (the worker was seen at 242 s of its 300 in the 30 days to
  2026-11-12). Jobs not reached stay queued, untouched, for the next tick a minute later. Which company's job comes next
  is the claim's to decide (claim_document_jobs draws a company per job).

  The run also stops when the reader or the model provider has failed UNAVAILABLE_IN_A_ROW jobs in a row, as the read
  backfill does: it is down, not those documents, and a run with no count to stop it would otherwise spend an attempt
  of every due job within minutes, so one long outage would use up every job's attempts. The next tick tries again.

  `commit` (the cron passes its session's) makes the sweep, each claim and each settle durable as it happens, as each
  PostgREST call was: a worker that dies mid-run leaves its claim counted (attempts, the ten-minute takeover) and its
  finished jobs settled, instead of rolling them back to be claimed again forever. `{claimed, done, failed}`."""
  clock = now or _date_now
  await _fail_abandoned_jobs(session)
  if commit is not None:
    await commit()
  summary = {"claimed": 0, "done": 0, "failed": 0}
  identities: dict[str, CompanyIdentity] = {}
  outages_in_a_row = 0

  while clock() < deadline_at and outages_in_a_row < UNAVAILABLE_IN_A_ROW:
    jobs = await _claim(session, lambda: repository.claim_document_jobs(session, 1, worker))
    if commit is not None:
      await commit()
    if not jobs:
      break
    summary["claimed"] += 1
    outcome = await _run_claimed(session, jobs[0], identities, clock)
    if "error" in outcome:
      summary["failed"] += 1
    else:
      summary["done"] += 1
    outages_in_a_row = outages_in_a_row + 1 if "error" in outcome and _waits_out_outage(outcome["error"]) else 0
    if commit is not None:
      await commit()
  if outages_in_a_row >= UNAVAILABLE_IN_A_ROW:
    log.warn("document jobs stopped: the reader or the model provider failed jobs in a row", {"inARow": outages_in_a_row, **summary})
  return summary


async def _fail_abandoned_jobs(session: Any) -> None:
  """A worker that died during a job's last attempt never reaches the except that reports giving up, and no claim takes
  the job over, so it stayed 'running' and its document unread (#115). The database fails such jobs; this reports
  them. A failed sweep never stops the run: the next tick sweeps again."""
  try:
    async with session.begin_nested():
      jobs = await repository.fail_abandoned_document_jobs(session)
  except Exception as err:
    log.error("abandoned document job sweep failed", {"reason": _db_message(err)})  # noqa: TRY400 (logged as the TS logged it)
    return
  if jobs:
    log.error(
      "document jobs abandoned on their last attempt",
      {"count": len(jobs), "jobs": [job["id"] for job in jobs], "companies": list(dict.fromkeys(job["company_id"] for job in jobs))},
    )


def _caused_by_database(err: BaseException) -> bool:
  seen: set[int] = set()
  current: BaseException | None = err
  while current is not None and id(current) not in seen:
    if isinstance(current, DBAPIError):
      return True
    seen.add(id(current))
    current = current.__cause__ or current.__context__
  return False


async def _run_claimed(session: Any, job: ClaimedJob, identities: dict[str, CompanyIdentity], now: Clock) -> dict[str, str]:
  """One claimed job: run its step, settle it done or failed with backoff. `{kind, result}` or `{kind, error}`."""
  try:
    nested = await session.begin_nested()
    try:
      result = await _run_step(session, job, identities)
    except Exception as err:
      if _caused_by_database(err):
        await nested.rollback()
      else:
        await nested.commit()
      raise
    await nested.commit()
    await _settle_job(session, job, {"status": "done", "result": result, "last_error": None})
    return {"kind": job["kind"], "result": result}
  except Exception as err:
    reason = js_slice(_db_message(err), 500)
    # The period-lock trigger on document_attachments (migration 017) refuses every write to a document on an entry in
    # a locked or closed period, Arkiv's type and read stamps included. Retrying buys nothing and five attempts with
    # backoff ate the worker's minute (prod 2026-09-24), so the job is settled as skipped; the document stays untyped
    # until the lock changes.
    if is_period_lock_refusal(reason):
      await _settle_job(session, job, {"status": "done", "result": "skipped: period_locked", "last_error": reason})
      return {"kind": job["kind"], "result": "skipped: period_locked"}
    fields = {"job": job["id"], "kind": job["kind"], "doc": job["document_id"], "company": job["company_id"], "attempt": job["attempts"], "reason": reason}
    # The same prompt gets the same answer: four more attempts only spend calls (seen 2026-11-09). Settled at once, and
    # reported once, since the document stays untyped until it is read again or a person types it.
    if job["kind"] == "classify" and reason.startswith(SCHEMA_MISMATCH):
      await _settle_job(session, job, {"status": "done", "result": SCHEMA_MISS_RESULT, "last_error": reason})
      log.error("document classification did not match schema, left for a person", fields)  # noqa: TRY400 (logged as the TS logged it)
      return {"kind": job["kind"], "result": SCHEMA_MISS_RESULT}
    # The reader gave the document up: five readings without an answer, counted on the document across the queue and
    # the backfill (api.documents.read.store). The job ends with it, out of attempts, so no claim takes it again and
    # the upload surface shows the read as failed. The reader reported it; this does not report it twice.
    if job["kind"] == "read" and reason.startswith(READ_GAVE_UP):
      await _settle_job(session, job, {"status": "failed", "attempts": max(job["attempts"], MAX_ATTEMPTS), "last_error": reason})
      log.warn("document job ended: the reader gave the document up", fields)
      return {"kind": job["kind"], "error": reason}
    # A call cut by the run's own stop is not the provider being down: the step did not fit in what was left of the run
    # (a job claimed late, a long scan). It is tried again on the short schedule, where the next run gives it the whole
    # run, instead of waiting half an hour for an outage that is not there. The attempt stays spent: a step that never
    # fits must run out of attempts, not come back every minute for good.
    wait_out = _waits_out_outage(reason)
    run_after = datetime.fromtimestamp((now() + _backoff_ms(job["attempts"], wait_out)) / 1000, UTC)
    await _settle_job(session, job, {"status": "failed", "last_error": reason, "run_after": run_after})
    # The last attempt leaves the document unread or untyped for good: that reaches error tracking, a retry does not.
    if job["attempts"] >= MAX_ATTEMPTS:
      log.error("document job gave up", fields)  # noqa: TRY400 (logged as the TS logged it)
    else:
      log.warn("document job failed", fields)
    return {"kind": job["kind"], "error": reason}


async def run_document_job_for(session: Any, document_id: str, worker: str, now: Clock | None = None) -> dict[str, str] | None:
  """Runs the one due step of a single document now: the upload surface polls this while a person watches, so a
  document lands in seconds instead of on the next cron ticks. None when the document has nothing due, or when its step
  is the worker's to run (_left_to_worker)."""
  clock = now or _date_now
  open_steps = await repository.fetch(
    session,
    "SELECT status, attempts, max_attempts, last_error, run_after FROM document_jobs WHERE document_id = CAST(CAST(:d AS text) AS uuid) AND status <> 'done'",
    {"d": document_id},
  )
  if open_steps.error is not None:
    raise RuntimeError(f"jobs fetch failed: {open_steps.error['message']}")
  at = clock()
  if any(_left_to_worker(step, at) for step in open_steps.rows):
    return None
  jobs = await _claim(session, lambda: repository.claim_document_job_for(session, document_id, worker))
  if not jobs:
    return None
  return await _run_claimed(session, jobs[0], {}, clock)


def _left_to_worker(step: dict[str, Any], now: float) -> bool:
  """A step run_document_job_for leaves to the worker cron, which claims a step only once its run_after is due, where
  claim_document_job_for takes a failed step at once, backoff or not. Only a step the queue will still run: one out of
  attempts is never claimed again, and must not keep the document's other steps from running.

  - Cut by its run's deadline, due or not: the route that calls this has a minute, the worker five. Without this every
    poll of a person watching a long scan would start the read again, be cut again and spend an attempt, until none
    were left and a document the worker could have read was given up on.
  - Failed on the provider, while its wait is still ahead: each poll (every 1.5 s) asked the provider again and spent
    an attempt, so a one-minute outage used up all five, the job gave up and the upload showed the read as failed
    (#210). Left alone it spends one attempt a wait, as in the worker, and shows as on its way; once the wait is over a
    poll claims it, as before."""
  if not job_has_attempts_left(step):
    return False
  if is_run_deadline_cut(step.get("last_error")):
    return True
  return step["status"] == "failed" and _waits_out_outage(step.get("last_error") or "") and _epoch_ms(step["run_after"]) > now


def _epoch_ms(at: datetime | str) -> float:
  return (datetime.fromisoformat(at) if isinstance(at, str) else at).timestamp() * 1000


# document_jobs.max_attempts (the column default; nothing sets another).
MAX_ATTEMPTS = 5


def _backoff_ms(attempts: int, provider_outage: bool = False) -> int:
  """2, 4, 8, 16 minutes, capped at an hour. A provider outage waits 30, 60, 120 and 240 minutes instead
  (outage_backoff_minutes, the schedule a document's unanswered readings share), so the five attempts span about 7.5
  hours."""
  return (outage_backoff_minutes(attempts) if provider_outage else min(60, 2**attempts)) * 60_000


def _is_provider_outage(reason: str) -> bool:
  """The step failed on the reader or the model provider, not on the document."""
  return reason.startswith((READER_UNAVAILABLE, PROVIDER_UNAVAILABLE))


def _waits_out_outage(reason: str) -> bool:
  """The step waits out a provider outage: it failed on the reader or the provider, and not because its run's own stop
  cut it. Such a step gets the outage's backoff, and run_document_job_for leaves it alone until that is over."""
  return _is_provider_outage(reason) and not is_run_deadline_cut(reason)


_SETTLE_COLUMNS = ("status", "result", "last_error", "run_after", "attempts")


async def _settle_job(session: Any, job: ClaimedJob, patch: dict[str, Any]) -> None:
  columns = [c for c in _SETTLE_COLUMNS if c in patch]
  assignments = ", ".join([f"{c} = :{c}" for c in columns] + ["locked_at = NULL", "locked_by = NULL"])
  settled = await repository.fetch(session, f"UPDATE document_jobs SET {assignments} WHERE id = :id", {**{c: patch[c] for c in columns}, "id": job["id"]})
  if settled.error is not None:
    log.error("document job update failed", {"job": job["id"], "reason": settled.error["message"]})


async def _run_step(session: Any, job: ClaimedJob, identities: dict[str, CompanyIdentity]) -> str:
  """Run one step and queue the next. Returns a short outcome note; raises to fail the job and retry later."""
  kind = job["kind"]
  if kind == "read":
    return await _run_read(session, job)
  if kind == "classify":
    return await _run_classify(session, job, identities)
  if kind == "extract":
    return await _run_extract(session, job, identities)
  return await _run_derive(session, job)


async def _run_read(session: Any, job: ClaimedJob) -> str:
  fetched = await repository.fetch(
    session,
    f"SELECT {store.READABLE_COLUMNS}, admission_state FROM document_attachments WHERE id = CAST(CAST(:id AS text) AS uuid)",
    {"id": job["document_id"]},
  )
  if fetched.error is not None:
    raise RuntimeError(f"document fetch failed: {fetched.error['message']}")
  if fetched.first is None:
    return "skipped: not_found"
  doc = repository.readable_row(fetched.first)
  # A second pass finishes a document the lane capped at one page (an acting type): the extraction waited for it.
  finishing = doc.get("read_error") == "partial:budget"
  plan, out = await store.read_document_by_plan(session, doc)
  # A new iPhone photo gets its viewer preview now, so the first person to open it does not wait for the HEIC decode.
  if plan is not None and plan.lane == "live" and doc.get("mime_type") and doc["mime_type"] in HEIC_MIME_TYPES:
    await ensure_preview(documents_bucket(), {"id": doc["id"], "company_id": job["company_id"], "mime": doc["mime_type"], "storage_path": doc["storage_path"]})
  if plan is None or out is None:
    return "skipped: lane_done"
  if out["status"] == "error":
    raise RuntimeError(out["reason"])
  if out["status"] == "skipped":
    return f"skipped: {out['reason']}"
  # A booked document is typed when someone opens it (goal: agents answer correctly when asked).
  if not doc.get("doc_type") and not lanes.is_booked(doc):
    await documents_service.enqueue_document_job(session, job["company_id"], job["document_id"], "classify")
  elif finishing and doc.get("admission_state") == "admitted" and arkiv.is_arkiv_brain_enabled(job["company_id"]):
    await documents_service.enqueue_document_job(session, job["company_id"], job["document_id"], "extract")
  partial = f", partial: {out['partial']}" if out.get("partial") else ""
  return f"read {out['pages']} pages ({out['reader']}, {plan.lane}){partial}"


async def _run_classify(session: Any, job: ClaimedJob, identities: dict[str, CompanyIdentity]) -> str:
  out = await classify_document(session, job["document_id"], await _identity_for(session, job["company_id"], identities))
  if out.status == "error":
    raise RuntimeError(out.reason)
  if out.status == "skipped":
    return _skip_note(out.reason or "")
  await arkiv.record_arkiv_usage(session, job["company_id"], "documents", 1)
  assert out.classification is not None
  doc_type = out.classification.doc_type
  if out.admission == "admitted":
    # A loose history document read one page deep that turned out to be an acting type is read in full before it is
    # extracted.
    row = await repository.fetch(session, "SELECT read_error FROM document_attachments WHERE id = CAST(CAST(:id AS text) AS uuid)", {"id": job["document_id"]})
    capped = row.first is not None and row.first.get("read_error") == "partial:budget"
    if capped and lanes.is_acting_type(doc_type):
      await documents_service.enqueue_document_job(session, job["company_id"], job["document_id"], "read")
      return f"classified {doc_type} ({out.admission}), reading the rest"
    # The brain reads the record out of the document; the shelf stops at the type.
    if arkiv.is_arkiv_brain_enabled(job["company_id"]):
      await documents_service.enqueue_document_job(session, job["company_id"], job["document_id"], "extract")
  return f"classified {doc_type} ({out.admission})"


async def _run_extract(session: Any, job: ClaimedJob, identities: dict[str, CompanyIdentity]) -> str:
  if not arkiv.is_arkiv_brain_enabled(job["company_id"]):
    return "skipped: not_in_rollout"
  out = await extract_document(session, job["document_id"], await _identity_for(session, job["company_id"], identities))
  if out["status"] == "error":
    raise RuntimeError(out["reason"])
  if out["status"] == "skipped":
    return _skip_note(out["reason"])
  await arkiv.record_arkiv_usage(session, job["company_id"], "extractions", 1)
  if arkiv.agreement_kind_for(out["schemaType"]) or arkiv.has_fact_predicates(out["schemaType"]):
    await documents_service.enqueue_document_job(session, job["company_id"], job["document_id"], "derive")
  review = f", review: {', '.join(out['reviewFields'])}" if out["reviewFields"] else ""
  return f"extracted {out['schemaType']}{review}"


async def _run_derive(session: Any, job: ClaimedJob) -> str:
  if not arkiv.is_arkiv_brain_enabled(job["company_id"]):
    return "skipped: not_in_rollout"
  out = await arkiv.derive_document(session, job["document_id"])
  if out["status"] == "error":
    raise RuntimeError(out["reason"])
  facts = await arkiv.record_facts_for_document(session, job["document_id"])
  if facts["status"] == "error":
    raise RuntimeError(facts["reason"])
  fact_note = f"{facts['facts']} facts" if facts["status"] == "recorded" else f"facts skipped: {facts['reason']}"
  if out["status"] == "skipped":
    return f"skipped: {out['reason']}; {fact_note}"
  waiting = f", waiting on {', '.join(out['waitingOn'])}" if out["waitingOn"] else ""
  return f"derived {out['obligations']} obligations, {out['deadlines']} deadlines, {fact_note}{waiting}"


def _skip_note(reason: str) -> str:
  """Outcome note for a skip. A model that is not configured yet is worth waiting for, so that skip fails the job and
  retries."""
  if reason == "ai_unconfigured":
    raise RuntimeError("ai_unconfigured")
  return f"skipped: {reason}"


async def _identity_for(session: Any, company_id: str, cache: dict[str, CompanyIdentity]) -> CompanyIdentity:
  cached = cache.get(company_id)
  if cached is not None:
    return cached
  identity = await load_company_identity(session, company_id)
  cache[company_id] = identity
  return identity
