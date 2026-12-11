"""The documents crons (PLAN 4.5): Accounted's GET /api/documents/*/cron routes, now Dramatiq actors on the same UTC
schedules (vercel.json), each replacing its placeholder in api.worker.cron_placeholders.

- `documents.verify`   (0 3 * * *)       the WORM archive spot check: SHA-256 of the next batch, a ledger row each
- `documents.reanchor` (30 3 * * *)      re-anchor floating supplier-invoice documents
- `documents.read`     (*/5 * * * *)     the read backfill, queueing the classification of what it read
- `documents.classify` (2-59/5 * * * *)  the classify backfill and the stale-verdict requeue
- `documents.jobs`     (* * * * *)       the Arkiv job queue worker

There is no request to authenticate (no CRON_SECRET) and no maxDuration: a run is an actor. What the TS answered
with a 500 raises here (the worker records the failure); the JSON summaries are the actors' return values and their
log lines. Every run is cross-company by design, so its SQL is never company-scoped (plain statements; the ORM scope
is not entered).
"""

import hashlib
import json
import math
import time
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.ai.call_limit import with_ai_deadline
from api.bookkeeping import service as bookkeeping
from api.common.cron_context import CronContext, CronItemContext, with_cron_context
from api.common.db import DBContext, db_context
from api.common.error_messages import get_error_message
from api.common.js_json import js_to_number
from api.documents import repository, service
from api.documents.classify.classify import classify_unclassified_documents
from api.documents.classify.stale import requeue_stale_verdicts
from api.settings import settings
from api.worker import AsyncSessionMaker, TaskPriority, actor
from api.worker.cron_placeholders import crontab_trigger

# ── documents.verify ─────────────────────────────────────────────────────────────────────────────────────────────

# Measured ~0.8 s per document (download + hash + ledger append), so 200 documents fit Accounted's 300 s budget.
DEFAULT_VERIFY_BATCH_SIZE = 200


def verify_batch_size() -> int:
  """parseInt(process.env.DOCUMENT_VERIFY_BATCH_SIZE || '', 10) || 200."""
  from api.documents.js_number import js_parse_int

  return js_parse_int(settings.DOCUMENT_VERIFY_BATCH_SIZE or "") or DEFAULT_VERIFY_BATCH_SIZE


async def _record_check(session: AsyncSession, doc: dict[str, Any], result: str, computed_hash: str | None, detail: str | None) -> dict[str, Any] | None:
  """Append the outcome of one check to the integrity ledger. The write error is returned, never swallowed: a lost
  ledger row leaves the document at the head of the queue."""
  fetched = await repository.fetch(
    session,
    """
      INSERT INTO document_integrity_checks
        (company_id, document_id, checked_at, expected_sha256, computed_sha256, storage_path, result, detail)
      VALUES (:c, :d, :at, :expected, :computed, :path, :result, :detail)
    """,
    {
      "c": doc["company_id"],
      "d": doc["id"],
      "at": datetime.now(UTC),
      "expected": doc["sha256_hash"],
      "computed": computed_hash,
      "path": doc["storage_path"],
      "result": result,
      "detail": detail,
    },
  )
  return fetched.error


async def _audit(session: AsyncSession, doc: dict[str, Any], description: str, old_state: dict[str, Any], new_state: dict[str, Any]) -> dict[str, Any] | None:
  fetched = await repository.fetch(
    session,
    """
      INSERT INTO audit_log (user_id, company_id, action, table_name, record_id, description, old_state, new_state)
      VALUES (:u, :c, 'INTEGRITY_FAILURE', 'document_attachments', :d, :description, CAST(:old AS jsonb), CAST(:new AS jsonb))
    """,
    {"u": doc["user_id"], "c": doc["company_id"], "d": doc["id"], "description": description, "old": json.dumps(old_state), "new": json.dumps(new_state)},
  )
  return fetched.error


async def run_verify(session: AsyncSession, ctx: CronContext, commit: Any = None) -> dict[str, Any]:
  """Spot-check WORM archive integrity by recomputing SHA-256 for the next batch (least recently checked first) and
  appending the outcome to document_integrity_checks. Hash mismatches and unreadable objects also get an
  INTEGRITY_FAILURE audit row. Never writes document_attachments (enforce_period_lock_documents rejects every update
  of a document in a closed or locked period).

  `commit` (the actor passes session.commit) runs after each document, whatever its outcome: every INTEGRITY_FAILURE
  audit row and every ledger row was its own PostgREST write in the TS, durable as soon as it was written, so a worker
  that dies mid-batch loses at most the document in hand."""
  documents = await repository.next_documents_for_integrity_check(session, verify_batch_size())
  if not documents:
    return {"message": "No documents to verify", "processed": 0}

  counts = {"verified": 0, "failures": 0, "missing_objects": 0, "write_failures": 0}

  async def check(doc: dict[str, Any], item: CronItemContext) -> None:
    # Dual-layout download: a concurrent storage-path backfill can re-home an object mid-batch; the helper tries the
    # stored pointer first, then the alternate layout.
    stored = await bookkeeping.download_document_object(doc["storage_path"], doc["company_id"])
    if stored.error is not None or stored.data is None:
      reason = stored.error or "download_failed"
      audit_error = await _audit(
        session,
        doc,
        f'DOCUMENT_OBJECT_MISSING: storage object for document "{doc["file_name"]}" at "{doc["storage_path"]}" could not be downloaded: {reason}',
        {"sha256_hash": doc["sha256_hash"]},
        {"reason": "DOCUMENT_OBJECT_MISSING", "download_error": reason},
      )
      if audit_error is not None:
        # No ledger row, so the document keeps its place at the head of the queue and the incident is retried.
        counts["write_failures"] += 1
        item.log.error("audit insert failed for missing object", error=audit_error["message"], documentId=str(doc["id"]))
        raise RuntimeError(f"audit insert failed for missing object: {audit_error['message']}")
      ledger_error = await _record_check(session, doc, "object_missing", None, f"DOCUMENT_OBJECT_MISSING: {reason}")
      if ledger_error is not None:
        counts["write_failures"] += 1
        item.log.error("integrity ledger write failed", error=ledger_error["message"], documentId=str(doc["id"]), result="object_missing")
        raise RuntimeError(f"integrity ledger write failed: {ledger_error['message']}")
      counts["missing_objects"] += 1
      item.log.error("document object missing", error=reason, documentId=str(doc["id"]), fileName=doc["file_name"], storagePath=doc["storage_path"])
      raise RuntimeError(f"DOCUMENT_OBJECT_MISSING: {reason}")

    computed_hash = hashlib.sha256(stored.data).hexdigest()
    is_valid = computed_hash == doc["sha256_hash"]
    if not is_valid:
      # Audit row before ledger row: if the audit write failed after the ledger row landed, the incident would be lost.
      audit_error = await _audit(
        session,
        doc,
        f'Integrity check failed for document "{doc["file_name"]}": stored hash {doc["sha256_hash"]}, computed hash {computed_hash}',
        {"sha256_hash": doc["sha256_hash"]},
        {"computed_hash": computed_hash},
      )
      if audit_error is not None:
        counts["write_failures"] += 1
        item.log.error("audit insert failed for hash mismatch", error=audit_error["message"], documentId=str(doc["id"]))
        raise RuntimeError(f"audit insert failed for hash mismatch: {audit_error['message']}")

    ledger_error = await _record_check(
      session,
      doc,
      "passed" if is_valid else "hash_mismatch",
      computed_hash,
      None if is_valid else f"stored hash {doc['sha256_hash']}, computed hash {computed_hash}",
    )
    if ledger_error is not None:
      counts["write_failures"] += 1
      item.log.error(
        "integrity ledger write failed", error=ledger_error["message"], documentId=str(doc["id"]), result="passed" if is_valid else "hash_mismatch"
      )
      raise RuntimeError(f"integrity ledger write failed: {ledger_error['message']}")
    if not is_valid:
      item.log.error("integrity failure", documentId=str(doc["id"]), fileName=doc["file_name"], storedHash=doc["sha256_hash"], computedHash=computed_hash)
      counts["failures"] += 1
    else:
      counts["verified"] += 1

  async def check_and_commit(doc: dict[str, Any], item: CronItemContext) -> None:
    try:
      await check(doc, item)
    finally:
      if commit is not None:
        await commit()

  summary = await ctx.for_each("document", documents, check_and_commit)
  ctx.log.info(
    "document verify summary",
    processed=summary.total,
    verified=counts["verified"],
    failures=counts["failures"],
    missingObjects=counts["missing_objects"],
    writeFailures=counts["write_failures"],
    downloadErrors=summary.failed,
  )
  if counts["write_failures"] > 0:
    # Loud on its own line: a rejected ledger write means the queue does not advance.
    ctx.log.error("integrity ledger writes rejected", processed=summary.total, writeFailures=counts["write_failures"])
  return {
    "processed": summary.total,
    "verified": counts["verified"],
    "failures": counts["failures"],
    "missingObjects": counts["missing_objects"],
    "writeFailures": counts["write_failures"],
    "errors": summary.failed,
  }


# ── documents.reanchor ───────────────────────────────────────────────────────────────────────────────────────────


async def run_reanchor(session: AsyncSession, ctx: CronContext) -> dict[str, Any]:
  """Re-anchor supplier-invoice retained documents left floating although the invoice has a posted verifikat.
  Idempotent: an anchored document is never moved, locked/closed periods are skipped."""
  result = await bookkeeping.sweep_floating_supplier_invoice_documents(session)
  ctx.log.info("reanchor sweep finished", **result)
  return {"data": result}


# ── documents.read ───────────────────────────────────────────────────────────────────────────────────────────────

READ_BATCH = 40
# No document is started past this point, counted from when the run started; the rest stays unread for the next run.
READ_TIME_BUDGET_MS = 180_000
# No model call is still open past this point (api.ai.call_limit). The budget above only stood between documents, and a
# page read by the model had no time limit at all, so one long scan started late ran into the run's end. A document
# cut here is not stamped: it stays unread, and leads the next run with the whole run ahead of it.
READ_MODEL_STOP_MS = 280_000


def backfill_pages_per_day() -> int:
  """Vision pages per company and day the backfill may spend on history (older than 30 days); 0 (the default)
  means history is read from text layers only, untyped, and the rest waits for a question."""
  raw = settings.ARKIV_BACKFILL_PAGES_PER_DAY
  n = js_to_number(raw) if raw else 0.0
  return math.floor(n) if math.isfinite(n) and n > 0 else 0


async def run_read(session: AsyncSession, ctx: CronContext) -> dict[str, Any]:
  """Read documents that have no page text yet, a bounded batch per run. A recent document read here gets typed
  like one that arrived today; history is typed only under a budget (typing is a model call)."""
  budget = backfill_pages_per_day()

  async def on_read(doc: dict[str, Any], _outcome: dict[str, Any] | None = None) -> None:
    company_id = doc.get("company_id")
    if not company_id or doc.get("doc_type"):
      return
    # Booked documents are typed when someone opens them, not in the background.
    if service.is_booked(doc):
      return
    if budget <= 0 and service.read_lane_for(doc) != "live":
      return
    try:
      await service.enqueue_document_job(session, company_id, doc["id"], "classify")
    except Exception as err:
      ctx.log.warning("classify not queued after backfill read", doc=str(doc["id"]), reason=str(err))

  # Each document's read is committed as it is counted (the store's `commit`), as each PostgREST write was.
  counts = await with_ai_deadline(
    ctx.started_at + READ_MODEL_STOP_MS,
    lambda: service.read_unread_documents(
      session, READ_BATCH, deadline_at=ctx.started_at + READ_TIME_BUDGET_MS, budget_pages_per_day=budget, on_read=on_read, commit=session.commit
    ),
  )
  ctx.log.info("document read backfill", **counts)
  return {"ok": True, **counts}


# ── documents.classify ───────────────────────────────────────────────────────────────────────────────────────────

CLASSIFY_BATCH_PER_COMPANY = 10
CLASSIFY_MAX_COMPANIES = 20
# No document is started past this point, counted from when the run started. A classification is one model call, a few
# seconds normally and ~15 s in a provider 503 burst, so twenty companies of ten documents could take ten minutes and
# the run was killed at 300 s. The check sits in front of every document; what is left stays untyped, and the next run
# five minutes later takes it.
CLASSIFY_TIME_BUDGET_MS = 200_000
# No model call is still open past this point (api.ai.call_limit): a document started just inside the budget gets what
# is left up to here, and the 30 s after it are for recording the outcome and re-queueing stale verdicts.
CLASSIFY_MODEL_STOP_MS = 270_000
# Every 5 minutes: at most 7 200 re-runs a day while a rule change drains, one cheap model call each.
STALE_PER_RUN = 25


async def run_classify(session: AsyncSession, ctx: CronContext) -> dict[str, Any]:
  """Classify documents that have page text but no type yet (the shelf is on for everyone: the companies come from
  the newest such rows), a bounded batch per company; then re-queue model verdicts the current rules might change."""
  fetched = await repository.fetch(
    session,
    """
      SELECT company_id FROM document_attachments
      WHERE doc_type IS NULL AND pages_read_at IS NOT NULL AND page_count > 0
      ORDER BY created_at DESC
      LIMIT 500
    """,
  )
  if fetched.error is not None:
    ctx.log.error("classify backfill fetch failed", reason=fetched.error["message"])
    raise RuntimeError(f"classify backfill fetch failed: {fetched.error['message']}")
  companies: list[str] = []
  for r in fetched.rows:
    company_id = str(r["company_id"]) if r["company_id"] else None
    if company_id and company_id not in companies:
      companies.append(company_id)
  companies = companies[:CLASSIFY_MAX_COMPANIES]
  totals = {"companies": len(companies), "processed": 0, "classified": 0, "held": 0, "skipped": 0, "errors": 0, "deferred": 0, "deferredCompanies": 0}
  deadline_at = ctx.started_at + CLASSIFY_TIME_BUDGET_MS

  async def classify_companies() -> None:
    for index, company_id in enumerate(companies):
      if time.time() * 1000 >= deadline_at:
        totals["deferredCompanies"] = len(companies) - index
        break
      c = await classify_unclassified_documents(session, company_id, CLASSIFY_BATCH_PER_COMPANY, deadline_at=deadline_at)
      for key, value in c.to_dict().items():
        totals[key] += value

  await with_ai_deadline(ctx.started_at + CLASSIFY_MODEL_STOP_MS, classify_companies)
  stale = {"candidates": 0, "queued": 0, "skipped": 0}
  try:
    async with session.begin_nested():
      stale = (await requeue_stale_verdicts(session, STALE_PER_RUN)).to_dict()
  except Exception as err:
    ctx.log.error("stale verdicts requeue failed", reason=str(err))  # noqa: TRY400 (logged as the TS logged it)
  ctx.log.info("document classify backfill", **totals, stale=stale)
  return {"ok": True, **totals, "stale": stale}


# ── documents.jobs ───────────────────────────────────────────────────────────────────────────────────────────────

JOBS_BACKFILL_LIMIT = 20
# No job is claimed past this point, counted from when the run started; the rest stays queued for the next tick. It is
# the only stop while jobs are due: a cap of 8 jobs a run held a migration import's read jobs over every company's
# documents for about 35 hours (Accounted production, 2026-11-22).
JOBS_TIME_BUDGET_MS = 180_000
# No model call is still open past this point (api.ai.call_limit), so the last job is settled, failed with the
# provider's backoff if its call was cut, inside the run instead of being killed mid-step.
JOBS_MODEL_STOP_MS = 280_000


class DocumentJobsIncomplete(RuntimeError):
  """The jobs ran, but the run did not do all of its work (the extraction top-up failed): Accounted's 500 with
  `{ ok: false, backfilled, ...summary, error }`, which the run carries in `body`."""

  def __init__(self, body: dict[str, Any]) -> None:
    super().__init__(body["error"])
    self.body = body


async def run_jobs(session: AsyncSession, ctx: CronContext) -> dict[str, Any]:
  """Queue extract jobs for admitted documents that never had one, then claim due document jobs one at a time and
  run them until none is due or the time budget is spent. Ticks may overlap; the claim skips locked rows, so no job
  runs twice. The worker id names the release (Accounted's VERCEL_DEPLOYMENT_ID)."""
  # The top-up is a convenience for one kind of job; the claims are what every upload waits on. In one try with them,
  # a failing top-up stopped every claim, and queued jobs hold their documents out of the backfills, so nothing read
  # or typed anything while it failed. It is reported and the queue runs.
  backfilled: int | None = None
  top_up_error: Exception | None = None
  try:
    backfilled = await service.enqueue_missing_extractions(session, JOBS_BACKFILL_LIMIT)
  except Exception as err:
    top_up_error = err
    ctx.log.error("extraction top-up failed, running the queue without it", reason=str(err))  # noqa: TRY400 (logged as the TS logged it)
  try:
    # The claim and each settle are committed as they happen (the queue's `commit`), as each PostgREST call was.
    summary = await with_ai_deadline(
      ctx.started_at + JOBS_MODEL_STOP_MS,
      lambda: service.run_document_jobs(
        session, worker=f"cron:{settings.RELEASE or 'local'}", deadline_at=ctx.started_at + JOBS_TIME_BUDGET_MS, commit=session.commit
      ),
    )
  except Exception as err:
    ctx.log.error("document jobs failed", reason=str(err))  # noqa: TRY400 (logged as the TS logged it)
    raise
  ctx.log.info("document jobs", backfilled=backfilled, **summary)
  # The jobs ran, but the run did not do all of its work: a success would say it had.
  if top_up_error is not None:
    raise DocumentJobsIncomplete({"ok": False, "backfilled": backfilled, **summary, "error": str(get_error_message(top_up_error))})
  return {"ok": True, "backfilled": backfilled, **summary}


# ── The actors ───────────────────────────────────────────────────────────────────────────────────────────────────


async def _run(name: str, run: Any) -> dict[str, Any]:
  @with_cron_context(name)
  async def wrapped(ctx: CronContext) -> dict[str, Any]:
    with db_context(DBContext(actor_type="cron", actor_label=name)):
      async with AsyncSessionMaker() as session:
        result = await run(session, ctx)
        await session.commit()
        return result

  return await wrapped()


@actor(actor_name="documents.verify", priority=TaskPriority.LOW, cron_trigger=crontab_trigger("0 3 * * *"))
async def documents_verify() -> None:
  await _run("cron.documents_verify", lambda session, ctx: run_verify(session, ctx, commit=session.commit))


@actor(actor_name="documents.reanchor", priority=TaskPriority.LOW, cron_trigger=crontab_trigger("30 3 * * *"))
async def documents_reanchor() -> None:
  await _run("cron.documents_reanchor", run_reanchor)


@actor(actor_name="documents.read", priority=TaskPriority.LOW, cron_trigger=crontab_trigger("*/5 * * * *"))
async def documents_read() -> None:
  await _run("documents.read", run_read)


@actor(actor_name="documents.classify", priority=TaskPriority.LOW, cron_trigger=crontab_trigger("2-59/5 * * * *"))
async def documents_classify() -> None:
  await _run("documents.classify", run_classify)


@actor(actor_name="documents.jobs", priority=TaskPriority.LOW, cron_trigger=crontab_trigger("* * * * *"))
async def documents_jobs() -> None:
  await _run("documents.jobs", run_jobs)
