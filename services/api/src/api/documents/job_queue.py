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

import re
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.exc import DBAPIError

from api.arkiv import service as arkiv
from api.common.js_error import database_error_fields, js_slice
from api.common.logger import create_logger
from api.documents import repository
from api.documents import service as documents_service
from api.documents.classify.classify import CompanyIdentity, classify_document, load_company_identity
from api.documents.extract.store import extract_document
from api.documents.preview import documents_bucket, ensure_preview
from api.documents.read import lanes, store
from api.documents.read.image import HEIC_MIME_TYPES

log = create_logger("documents/jobs")

# ClaimedJob: `{id, company_id, document_id, kind, attempts}`. RunSummary: `{claimed, done, failed, returned}`
# (returned: claimed but handed back untouched because the time budget ran out).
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
  session: Any, *, limit: int, worker: str, budget_ms: int, now: Clock | None = None, commit: Callable[[], Awaitable[None]] | None = None
) -> dict[str, int]:
  """Claim due jobs and run them. `commit` (the cron passes its session's) makes the claim and each settle durable as
  it happens, as each PostgREST call was: a worker that dies mid-batch leaves its claims counted (attempts, the
  ten-minute takeover) and its finished jobs settled, instead of rolling them back to be claimed again forever."""
  clock = now or _date_now
  deadline = clock() + budget_ms
  jobs = await _claim(session, lambda: repository.claim_document_jobs(session, limit, worker))
  if commit is not None:
    await commit()
  summary = {"claimed": len(jobs), "done": 0, "failed": 0, "returned": 0}
  identities: dict[str, CompanyIdentity] = {}

  for job in jobs:
    if clock() > deadline:
      await _settle_job(session, job, {"status": "queued", "attempts": job["attempts"] - 1})
      summary["returned"] += 1
    else:
      outcome = await _run_claimed(session, job, identities, clock)
      if "error" in outcome:
        summary["failed"] += 1
      else:
        summary["done"] += 1
    if commit is not None:
      await commit()
  return summary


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
    if _PERIOD_LOCKED_RE.search(reason):
      await _settle_job(session, job, {"status": "done", "result": "skipped: period_locked", "last_error": reason})
      return {"kind": job["kind"], "result": "skipped: period_locked"}
    run_after = datetime.fromtimestamp((now() + _backoff_ms(job["attempts"])) / 1000, UTC)
    await _settle_job(session, job, {"status": "failed", "last_error": reason, "run_after": run_after})
    log.warn("document job failed", {"job": job["id"], "kind": job["kind"], "doc": job["document_id"], "attempt": job["attempts"], "reason": reason})
    return {"kind": job["kind"], "error": reason}


async def run_document_job_for(session: Any, document_id: str, worker: str) -> dict[str, str] | None:
  """Runs the one due step of a single document now: the upload surface polls this while a person watches, so a
  document lands in seconds instead of on the next cron ticks. None when the document has nothing due."""
  jobs = await _claim(session, lambda: repository.claim_document_job_for(session, document_id, worker))
  if not jobs:
    return None
  return await _run_claimed(session, jobs[0], {}, _date_now)


def _backoff_ms(attempts: int) -> int:
  """2, 4, 8, 16, 32 minutes, capped at an hour."""
  return min(60, 2**attempts) * 60_000


# The period-lock trigger on document_attachments (migration 017) refuses every write to a document that sits on an
# entry in a locked or closed period, Arkiv's type and read stamps included. Retrying buys nothing and five attempts
# with backoff ate the worker's minute (prod 2026-09-24: eight such failures an hour ahead of a person's uploads). The
# job is settled as skipped; the document stays untyped until the lock or the trigger changes.
_PERIOD_LOCKED_RE = re.compile(r"locked/closed fiscal period|Bokföringen är låst", re.IGNORECASE)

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
  if arkiv.is_arkiv_enabled(job["company_id"]):
    # A booked document is typed when someone opens it (goal: agents answer correctly when asked).
    if not doc.get("doc_type") and not lanes.is_booked(doc):
      await documents_service.enqueue_document_job(session, job["company_id"], job["document_id"], "classify")
    elif finishing and doc.get("admission_state") == "admitted" and arkiv.is_arkiv_brain_enabled(job["company_id"]):
      await documents_service.enqueue_document_job(session, job["company_id"], job["document_id"], "extract")
  partial = f", partial: {out['partial']}" if out.get("partial") else ""
  return f"read {out['pages']} pages ({out['reader']}, {plan.lane}){partial}"


async def _run_classify(session: Any, job: ClaimedJob, identities: dict[str, CompanyIdentity]) -> str:
  if not arkiv.is_arkiv_enabled(job["company_id"]):
    return "skipped: not_in_rollout"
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
