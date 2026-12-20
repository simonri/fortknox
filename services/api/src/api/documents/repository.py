"""The documents RPCs documents.api.01's routes and crons call (db_objects disposition python_service), ported from
their SQL in schema/accounted_public_schema.sql, and the savepoint helper the routes read through.

Each PostgREST call of the TS was its own statement: a failed one answered `{ error }` and the route went on. Here a
failed statement inside the request's transaction would abort it, so `fetch` runs each read in a savepoint and hands
back the error the way supabase-js did.
"""

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.db import sanctioned
from api.common.js_error import database_error_fields


@dataclass(frozen=True, slots=True)
class Fetched:
  """`{ data, error }` of one supabase-js read: the rows, or the driver's error (`{code, message, ...}`)."""

  rows: list[dict[str, Any]]
  error: dict[str, Any] | None = None

  @property
  def first(self) -> dict[str, Any] | None:
    return self.rows[0] if self.rows else None


async def fetch(session: AsyncSession, sql: str, params: dict[str, Any] | None = None) -> Fetched:
  try:
    async with session.begin_nested():
      result = await session.execute(text(sql), params or {})
      rows = [dict(r) for r in result.mappings().all()] if result.returns_rows else []
  except Exception as e:
    fields = database_error_fields(e)
    if fields is None:
      raise
    return Fetched(rows=[], error=fields)
  return Fetched(rows=rows)


async def reached_the_books(session: AsyncSession, company_id: UUID, document: dict[str, Any]) -> bool:
  """Whether an archived document went anywhere a person works it: a verifikat holds it, or an inbox item carries it.
  A failed lookup answers False, which stores the upload as the route did before the dedupe."""
  if document.get("journal_entry_id"):
    return True
  found = await fetch(
    session,
    "SELECT id FROM invoice_inbox_items WHERE company_id = :c AND document_id = CAST(CAST(:d AS text) AS uuid) LIMIT 1",
    {"c": company_id, "d": str(document["id"])},
  )
  return found.error is None and len(found.rows) > 0


async def stamp_abandoned_reading(session: AsyncSession, company_id: UUID, document_id: str, extracted_at: Any, stamp: str) -> Fetched:
  """`.update({ extracted_at, extraction_model }).eq('id').eq('company_id').is('extracted_at', null).select('id')`: the
  stamp of a reading that never finished, written only while the row is still unstamped (the updated ids)."""
  return await fetch(
    session,
    """
      UPDATE document_attachments SET extracted_at = :at, extraction_model = :stamp
      WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c AND extracted_at IS NULL
      RETURNING id
    """,
    {"at": extracted_at, "stamp": stamp, "id": document_id, "c": company_id},
  )


class RpcError(Exception):
  """A RAISE of a ported RPC: its message and SQLSTATE, as the PostgREST error carried them."""

  def __init__(self, message: str, code: str = "P0001") -> None:
    super().__init__(message)
    self.message = message
    self.code = code
    # The name asyncpg's PostgresError gives the code, which callers and tests read off a database refusal.
    self.sqlstate = code


async def detach_underlag_duplicate(session: AsyncSession, company_id: UUID, document_id: str, user_id: UUID) -> dict[str, Any]:
  """The `detach_underlag_duplicate(p_company_id, p_document_id, p_user_id)` RPC: detach a byte-identical duplicate
  underlag from its posted verifikat. Writer role, open and unlocked period, company lock date, another anchored
  identical underlag left, not pinned to a transaction or a supplier invoice; an append-only audit_log row is written
  before the carve-out UPDATE (under gnubok.allow_delete, as the RPC set it). Refusals raise RpcError (P0001) with the
  RPC's Swedish messages.

  The RPC's JWT branch (a non-member caller refused with 42501, and the actor forced to auth.uid()) is the route's
  context here: the route passes the authenticated user, whose membership of the active company the route context
  resolved, so the role check below is the one that answers."""
  actor = user_id
  caller_role = (
    await session.execute(text("SELECT role FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": company_id, "u": actor})
  ).scalar_one_or_none()
  if caller_role is None or caller_role not in ("owner", "admin", "member"):
    raise RpcError("Endast användare med skrivbehörighet kan koppla bort underlag.")

  doc = (
    (
      await session.execute(
        text("""
          SELECT d.id, d.company_id, d.journal_entry_id, d.file_name, d.is_current_version, d.sha256_hash
          FROM document_attachments d WHERE d.id = CAST(CAST(:d AS text) AS uuid) FOR UPDATE OF d
        """),
        {"d": document_id},
      )
    )
    .mappings()
    .first()
  )
  if doc is None or doc["company_id"] != company_id:
    raise RpcError("Underlaget hittades inte.")
  if doc["journal_entry_id"] is None:
    raise RpcError("Underlaget är inte kopplat till någon verifikation.")
  if doc["is_current_version"] is not True:
    raise RpcError("Endast den aktuella versionen av ett underlag kan kopplas bort.")

  entry = (
    (
      await session.execute(
        text("""
          SELECT je.id, je.entry_date, je.status, je.fiscal_period_id, je.company_id AS entry_company_id
          FROM journal_entries je WHERE je.id = :e FOR UPDATE OF je
        """),
        {"e": doc["journal_entry_id"]},
      )
    )
    .mappings()
    .first()
  )
  if entry is None or entry["entry_company_id"] != company_id:
    raise RpcError("Verifikationen hittades inte.")
  if entry["status"] != "posted":
    raise RpcError("Underlag kan bara kopplas bort från bokförda verifikat.")

  period = (await session.execute(text("SELECT is_closed, locked_at FROM fiscal_periods WHERE id = :p"), {"p": entry["fiscal_period_id"]})).mappings().first()
  if period is not None and (period["is_closed"] or period["locked_at"] is not None):
    raise RpcError("Perioden är stängd eller låst: underlaget kan inte kopplas bort.")

  lock_date = (
    await session.execute(text("SELECT bookkeeping_locked_through FROM company_settings WHERE company_id = :c"), {"c": company_id})
  ).scalar_one_or_none()
  if lock_date is not None and entry["entry_date"] <= lock_date:
    # `RAISE ... '%'` renders a date as Postgres' ISO text.
    raise RpcError(f"Bokföringen är låst t.o.m. {lock_date.isoformat()}: underlaget kan inte kopplas bort.")

  # The verifikat must keep at least one anchored underlag (BFL 5 kap 7 par), and only a byte-identical duplicate may
  # leave: a remaining sibling must carry the same immutable sha256_hash.
  siblings, duplicates = (
    await session.execute(
      text("""
        SELECT count(*), count(*) FILTER (WHERE d.sha256_hash = :h)
        FROM document_attachments d
        WHERE d.journal_entry_id = :e AND d.company_id = :c AND d.is_current_version = true AND d.id <> :d
      """),
      {"h": doc["sha256_hash"], "e": doc["journal_entry_id"], "c": company_id, "d": doc["id"]},
    )
  ).one()
  if siblings == 0:
    raise RpcError("Verifikationen skulle stå utan underlag: det sista underlaget kan inte kopplas bort. Ersätt det med en ny version i stället.")
  if duplicates == 0:
    raise RpcError("Underlaget är inte en dubblett: ingen identisk kopia finns kvar på verifikationen. Bara dubbletter kan kopplas bort.")

  # A doc pinned to a bank transaction or serving as a supplier invoice's retained source document is replaced through
  # those flows, never detached.
  pinned_tx = (
    await session.execute(text("SELECT id FROM transactions WHERE document_id = :d AND company_id = :c LIMIT 1"), {"d": doc["id"], "c": company_id})
  ).scalar_one_or_none()
  if pinned_tx is not None:
    raise RpcError("Underlaget är kopplat till en banktransaktion och kan inte kopplas bort här. Byt transaktionens underlag i stället.")
  pinned_si = (
    await session.execute(text("SELECT id FROM supplier_invoices WHERE document_id = :d AND company_id = :c LIMIT 1"), {"d": doc["id"], "c": company_id})
  ).scalar_one_or_none()
  if pinned_si is not None:
    raise RpcError("Underlaget är leverantörsfakturans originalunderlag och kan inte kopplas bort. Ersätt det med en ny version i stället.")

  # Append-only audit FIRST: the carve-out below is only ever exercised in a transaction that has already recorded who
  # detached what from where. company_id is set explicitly.
  await session.execute(
    text("""
      INSERT INTO audit_log (user_id, company_id, action, table_name, record_id, actor_id, old_state, new_state, description)
      VALUES (:u, :c, 'UPDATE', 'document_attachments', :d, :u, CAST(:old AS jsonb), CAST(:new AS jsonb),
              'Dubblett-underlag frånkopplat från verifikation (annat underlag kvarstår)')
    """),
    {
      "u": actor,
      "c": company_id,
      "d": doc["id"],
      "old": json.dumps({"journal_entry_id": str(doc["journal_entry_id"]), "company_id": str(company_id), "file_name": doc["file_name"]}),
      "new": json.dumps({"journal_entry_id": None, "company_id": str(company_id), "file_name": doc["file_name"]}),
    },
  )
  async with sanctioned(session, "gnubok.allow_delete"):
    await session.execute(text("UPDATE document_attachments SET journal_entry_id = NULL, journal_entry_line_id = NULL WHERE id = :d"), {"d": doc["id"]})

  return {"detached": True, "document_id": str(doc["id"]), "journal_entry_id": str(doc["journal_entry_id"]), "remaining_documents": siblings}


async def search_document_pages(session: AsyncSession, company_id: UUID, query: str, limit: int = 20) -> list[dict[str, Any]]:
  """The `search_document_pages(p_company_id, p_query, p_limit)` RPC: full-text hits over the company's page text,
  best rank first, with a highlighted snippet per page."""
  result = await session.execute(
    text("""
      WITH q AS (SELECT websearch_to_tsquery('swedish', :q) AS tsq)
      SELECT p.document_id, p.page_no, d.file_name, ts_rank_cd(p.tsv, q.tsq) AS rank,
             ts_headline('swedish', p.text, q.tsq, 'MaxWords=24, MinWords=12, MaxFragments=1') AS headline
      FROM document_pages p
      JOIN document_attachments d ON d.id = p.document_id
      CROSS JOIN q
      WHERE p.company_id = :c AND p.tsv @@ q.tsq
      ORDER BY rank DESC, p.document_id, p.page_no
      LIMIT LEAST(GREATEST(COALESCE(CAST(:n AS integer), 20), 1), 100)
    """),
    {"c": company_id, "q": query, "n": limit},
  )
  return [dict(r) for r in result.mappings().all()]


async def next_documents_for_integrity_check(session: AsyncSession, limit: int = 200) -> list[dict[str, Any]]:
  """The `next_documents_for_integrity_check(p_limit)` RPC: the current versions least recently checked (never
  checked first), tie-broken on created_at, so the drain is a deterministic FIFO."""
  result = await session.execute(
    text("""
      SELECT d.id, d.user_id, d.company_id, d.storage_path, d.sha256_hash, d.file_name, last_check.checked_at AS last_checked_at
      FROM document_attachments d
      LEFT JOIN LATERAL (
        SELECT c.checked_at FROM document_integrity_checks c WHERE c.document_id = d.id ORDER BY c.checked_at DESC LIMIT 1
      ) last_check ON true
      WHERE d.is_current_version = true
      ORDER BY last_check.checked_at ASC NULLS FIRST, d.created_at ASC
      LIMIT LEAST(GREATEST(COALESCE(CAST(:n AS integer), 200), 1), 1000)
    """),
    {"n": limit},
  )
  return [dict(r) for r in result.mappings().all()]


async def save_document_extraction(
  session: AsyncSession,
  *,
  document_id: str,
  supersedes_id: Any,
  activity_id: str,
  schema_type: str,
  schema_version: int,
  extraction_pass: str,
  payload: str,
  validation: str,
  review_fields: list[str],
) -> str:
  """The `save_document_extraction(...)` RPC (documents.api.02): makes a new extraction the current record of its
  document, superseding the row the caller read. The document row lock serialises saves for one document; a current
  row other than `supersedes_id` (a model run ending after a person's correction) is refused with serialization_failure
  (40001), a missing document with no_data_found (P0002). One savepoint, so a refusal leaves nothing half written, as
  the RPC's own transaction did. `payload` and `validation` are JSON text."""
  async with session.begin_nested():
    company_id = (
      await session.execute(text("SELECT company_id FROM document_attachments WHERE id = CAST(CAST(:d AS text) AS uuid) FOR UPDATE"), {"d": document_id})
    ).scalar_one_or_none()
    if company_id is None:
      raise RpcError(f"document {document_id} not found", "P0002")
    current_id = (
      await session.execute(text("SELECT id FROM document_extractions WHERE document_id = CAST(CAST(:d AS text) AS uuid) AND is_current"), {"d": document_id})
    ).scalar_one_or_none()
    if (str(current_id) if current_id is not None else None) != (str(supersedes_id) if supersedes_id is not None else None):
      raise RpcError(f"extraction of document {document_id} changed since it was read", "40001")
    if current_id is not None:
      await session.execute(text("UPDATE document_extractions SET is_current = false WHERE id = :id"), {"id": current_id})
    new_id = (
      await session.execute(
        text("""
          INSERT INTO document_extractions
            (company_id, document_id, activity_id, schema_type, schema_version, pass, payload, validation, review_fields, supersedes_id)
          VALUES
            (:c, CAST(CAST(:d AS text) AS uuid), CAST(CAST(:a AS text) AS uuid), :t, :v, :p, CAST(:payload AS jsonb),
             CAST(:validation AS jsonb), CAST(:r AS text[]), :s)
          RETURNING id
        """),
        {
          "c": company_id,
          "d": document_id,
          "a": activity_id,
          "t": schema_type,
          "v": schema_version,
          "p": extraction_pass,
          "payload": payload,
          "validation": validation,
          "r": review_fields,
          "s": current_id,
        },
      )
    ).scalar_one()
    await session.execute(text("UPDATE document_attachments SET fields_extracted_at = now() WHERE id = CAST(CAST(:d AS text) AS uuid)"), {"d": document_id})
  return str(new_id)


# ── The document pipeline's queue and read backfill (documents.api.03) ─────────────────────────────────────────

_CLAIMED_COLUMNS = "j.id, j.company_id, j.document_id, j.kind, j.attempts"


def _claimed(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return [{**r, "id": str(r["id"]), "company_id": str(r["company_id"]), "document_id": str(r["document_id"])} for r in rows]


_DUE = """
  j.attempts < j.max_attempts
  AND j.run_after <= CAST(:now AS timestamptz)
  AND (
    j.status IN ('queued', 'failed')
    OR (j.status = 'running' AND j.locked_at < CAST(:now AS timestamptz) - interval '10 minutes')
  )
"""

# One round: each company's longest-due job (one short range scan of idx_document_jobs_open_by_company per company),
# the companies in a random order, the due test again on the locked row so a job another worker claimed meanwhile is
# dropped, never claimed twice.
_CLAIM_ROUND_SQL = f"""
  WITH RECURSIVE heads AS (
    (SELECT j.company_id, j.id
       FROM document_jobs j
      WHERE j.status <> 'done' AND {_DUE}
      ORDER BY j.company_id, j.run_after, j.created_at
      LIMIT 1)
    UNION ALL
    SELECT n.company_id, n.id
      FROM heads h
     CROSS JOIN LATERAL (
       SELECT j.company_id, j.id
         FROM document_jobs j
        WHERE j.status <> 'done' AND j.company_id > h.company_id AND {_DUE}
        ORDER BY j.company_id, j.run_after, j.created_at
        LIMIT 1
     ) n
  ),
  due AS (
    SELECT j.id
      FROM heads h
      JOIN document_jobs j ON j.id = h.id
     WHERE {_DUE}
     ORDER BY random()
     LIMIT :n
       FOR UPDATE OF j SKIP LOCKED
  )
  UPDATE document_jobs j
     SET status = 'running', locked_at = CAST(:now AS timestamptz), locked_by = :w, attempts = j.attempts + 1
    FROM due
   WHERE j.id = due.id
  RETURNING {_CLAIMED_COLUMNS}
"""

# Every company's next job was being claimed by another worker: the oldest due job of anyone, as the claim was before
# 20261123093100, rather than an empty answer the worker reads as an empty queue.
_CLAIM_OLDEST_SQL = f"""
  WITH due AS (
    SELECT j.id
      FROM document_jobs j
     WHERE {_DUE}
     ORDER BY j.run_after ASC, j.created_at ASC
     LIMIT :n
       FOR UPDATE SKIP LOCKED
  )
  UPDATE document_jobs j
     SET status = 'running', locked_at = CAST(:now AS timestamptz), locked_by = :w, attempts = j.attempts + 1
    FROM due
   WHERE j.id = due.id
  RETURNING {_CLAIMED_COLUMNS}
"""


async def claim_document_jobs(session: AsyncSession, batch_size: int | None, worker: str, now: datetime | None = None) -> list[dict[str, Any]]:
  """The `claim_document_jobs(p_batch_size, p_worker, p_now)` RPC (migration 20261123093100): due jobs (queued, failed
  past their backoff, or running under a worker that died ten minutes ago) taken over by this worker, attempts
  counted. Each claim draws a company at random among those with a due job and takes its longest-due job, so one
  company's bulk import never holds the others behind it; a batch larger than one fills in rounds of one job per
  company. SKIP LOCKED, so overlapping ticks never take the same job. Refuses a batch size outside (0, 500] (22023)."""
  if batch_size is None or batch_size <= 0 or batch_size > 500:
    raise RpcError(f"p_batch_size must be in (0, 500]; got {'<NULL>' if batch_size is None else batch_size}", "22023")
  if now is None:
    now = (await session.execute(text("SELECT now()"))).scalar_one()
  claimed: list[dict[str, Any]] = []
  while True:
    result = await session.execute(text(_CLAIM_ROUND_SQL), {"n": batch_size - len(claimed), "w": worker, "now": now})
    round_rows = [dict(r) for r in result.mappings().all()]
    claimed.extend(round_rows)
    if not round_rows or len(claimed) >= batch_size:
      break
  if not claimed:
    result = await session.execute(text(_CLAIM_OLDEST_SQL), {"n": batch_size, "w": worker, "now": now})
    claimed = [dict(r) for r in result.mappings().all()]
  return _claimed(claimed)


async def fail_abandoned_document_jobs(session: AsyncSession, now: datetime | None = None) -> list[dict[str, Any]]:
  """The `fail_abandoned_document_jobs(p_now)` function (migration 20261028221500): fails the jobs a worker that died
  left running on their last attempt (out of attempts, locked longer than the claims' ten-minute takeover window, so
  no claim takes them over), clearing the lock, and returns them for the worker to report. A failed row is what the
  last attempt's own except would have written, so enqueue_document_job can queue the step again."""
  result = await session.execute(
    text(f"""
      UPDATE document_jobs j
         SET status = 'failed',
             last_error = 'worker stopped during the last attempt',
             locked_at = NULL,
             locked_by = NULL
       WHERE j.status = 'running'
         AND j.attempts >= j.max_attempts
         AND j.locked_at < COALESCE(CAST(:now AS timestamptz), now()) - interval '10 minutes'
      RETURNING {_CLAIMED_COLUMNS}
    """),
    {"now": now},
  )
  return _claimed([dict(r) for r in result.mappings().all()])


async def claim_document_job_for(session: AsyncSession, document_id: str, worker: str) -> list[dict[str, Any]]:
  """The `claim_document_job_for(p_document_id, p_worker)` RPC: this document's oldest unfinished job, now. A failed
  step is retried at once for the person waiting, backoff or not."""
  result = await session.execute(
    text(f"""
      WITH due AS (
        SELECT j.id
        FROM document_jobs j
        WHERE j.document_id = CAST(CAST(:d AS text) AS uuid)
          AND j.attempts < j.max_attempts
          AND (
            j.status = 'queued'
            OR j.status = 'failed'
            OR (j.status = 'running' AND j.locked_at < now() - interval '10 minutes')
          )
        ORDER BY j.created_at ASC
        LIMIT 1
        FOR UPDATE SKIP LOCKED
      )
      UPDATE document_jobs j
      SET status = 'running', locked_at = now(), locked_by = :w, attempts = j.attempts + 1
      FROM due
      WHERE j.id = due.id
      RETURNING {_CLAIMED_COLUMNS}
    """),
    {"d": document_id, "w": worker},
  )
  return _claimed([dict(r) for r in result.mappings().all()])


async def enqueue_missing_document_extractions(session: AsyncSession, company_ids: list[str] | None, limit: int) -> int:
  """The `enqueue_missing_document_extractions(p_company_ids, p_limit)` RPC: extract jobs for admitted, typed, read
  documents (of these companies, or every company for None) that never had one, newest first; how many were queued."""
  result = await session.execute(
    text("""
      WITH missing AS (
        SELECT d.id, d.company_id
        FROM document_attachments d
        WHERE d.fields_extracted_at IS NULL
          AND d.doc_type IS NOT NULL
          AND d.admission_state = 'admitted'
          AND d.page_count > 0
          AND d.company_id IS NOT NULL
          AND (CAST(:ids AS uuid[]) IS NULL OR d.company_id = ANY (CAST(:ids AS uuid[])))
          AND NOT EXISTS (SELECT 1 FROM document_jobs j WHERE j.document_id = d.id AND j.kind = 'extract')
        ORDER BY d.created_at DESC
        LIMIT :n
      ), queued AS (
        INSERT INTO document_jobs (company_id, document_id, kind)
        SELECT company_id, id, 'extract' FROM missing
        ON CONFLICT (document_id, kind) DO NOTHING
        RETURNING 1
      )
      SELECT count(*)::int FROM queued
    """),
    {"ids": company_ids, "n": limit},
  )
  return int(result.scalar_one())


# The ReadableDocumentRow columns both candidate functions return.
_READABLE_COLUMNS = """
  d.id, d.company_id, d.storage_path, d.mime_type, d.created_at,
  d.journal_entry_id, d.journal_entry_line_id, d.doc_type, d.pages_read_at, d.read_error
"""

# Rows the read stamp cannot land on: enforce_period_lock_documents and block_migration_reset_source_mutation would
# refuse it.
_STAMPABLE = """
  AND NOT EXISTS (
    SELECT 1
    FROM journal_entries je
    JOIN fiscal_periods fp ON fp.id = je.fiscal_period_id
    WHERE je.id = d.journal_entry_id
      AND (fp.is_closed OR fp.locked_at IS NOT NULL)
  )
  AND NOT EXISTS (
    SELECT 1 FROM company_migration_resets r WHERE r.source_company_id = d.company_id
  )
"""


def readable_row(row: dict[str, Any]) -> dict[str, Any]:
  """A document row with its ids as strings, as PostgREST returned them."""
  ids = ("id", "company_id", "journal_entry_id", "journal_entry_line_id")
  return {**row, **{k: (str(row[k]) if row.get(k) is not None else None) for k in ids if k in row}}


# The job queue is reading the document, or still going to, and has acted within the hour (lib/documents/jobs/hold.ts
# holds the same rule for the classify backfill).
_HELD_BY_QUEUE = """
  SELECT 1
  FROM document_jobs j
  WHERE j.document_id = d.id
    AND j.kind = 'read'
    AND (
      (j.status = 'running' AND j.locked_at > now() - interval '1 hour')
      OR (j.status IN ('queued', 'failed') AND j.attempts < j.max_attempts AND j.run_after > now() - interval '1 hour')
    )
"""


# The batch the walk picked, read back by primary key through an array (the planner cannot turn it into a scan of the
# whole table); the walk tests only columns idx_document_attachments_backfill_walk holds, and the held jobs, the reset
# companies and the closed or locked periods are each one set per call.
BACKFILL_CANDIDATES_SQL = """
    SELECT d.id, d.company_id, d.storage_path, d.mime_type, d.created_at,
           d.journal_entry_id, d.journal_entry_line_id, d.doc_type, d.pages_read_at, d.read_error
    FROM document_attachments d
    WHERE d.id = ANY (ARRAY(
      SELECT w.id
      FROM document_attachments w
      LEFT JOIN journal_entries je ON je.company_id = w.company_id AND je.id = w.journal_entry_id
      WHERE w.pages_read_at IS NULL
        AND (w.mime_type IS NULL OR w.mime_type NOT IN ('application/xml', 'text/xml', 'application/json'))
        AND w.company_id NOT IN (SELECT r.source_company_id FROM company_migration_resets r)
        AND w.id NOT IN (
          SELECT j.document_id
          FROM document_jobs j
          WHERE j.kind = 'read'
            AND (
              (j.status = 'running' AND j.locked_at > now() - interval '1 hour')
              OR (j.status IN ('queued', 'failed') AND j.attempts < j.max_attempts AND j.run_after > now() - interval '1 hour')
            )
        )
        AND (w.read_retry_after IS NULL OR w.read_retry_after <= now())
        AND NOT coalesce(
          coalesce(
            je.fiscal_period_id,
            (SELECT o.fiscal_period_id FROM journal_entries o WHERE o.id = w.journal_entry_id)
          ) IN (SELECT fp.id FROM fiscal_periods fp WHERE fp.is_closed OR fp.locked_at IS NOT NULL),
          false
        )
      ORDER BY w.created_at DESC
      LIMIT greatest(0, least(coalesce(CAST(:n AS integer), 0), 500))
    ))
    ORDER BY d.created_at DESC
"""


async def document_backfill_candidates(session: AsyncSession, limit: int | None) -> Fetched:
  """The `document_backfill_candidates(p_limit)` RPC: unread documents the stamp can land on, newest first, structured
  archives, documents the job queue holds and documents still waiting out an unanswered reading left out; at most 500.
  Its body is the head one of 20261126010000."""
  fetched = await fetch(session, BACKFILL_CANDIDATES_SQL, {"n": limit})
  return Fetched(rows=[readable_row(r) for r in fetched.rows], error=fetched.error)


async def document_retry_candidates(session: AsyncSession, reasons: list[str], limit: int | None) -> Fetched:
  """The `document_retry_candidates(p_reasons, p_limit)` RPC: documents stamped with one of these read errors that the
  stamp can land on, that the job queue does not hold and whose last unanswered reading has waited out its time,
  oldest stamp first; at most 500."""
  fetched = await fetch(
    session,
    f"""
      SELECT {_READABLE_COLUMNS}
      FROM document_attachments d
      WHERE d.read_error = ANY (CAST(:reasons AS text[]))
        {_STAMPABLE}
        AND NOT EXISTS ({_HELD_BY_QUEUE})
        AND (d.read_retry_after IS NULL OR d.read_retry_after <= now())
      ORDER BY d.pages_read_at ASC
      LIMIT greatest(0, least(coalesce(CAST(:n AS integer), 0), 500))
    """,
    {"reasons": reasons, "n": limit},
  )
  return Fetched(rows=[readable_row(r) for r in fetched.rows], error=fetched.error)


async def note_document_read_unavailable(session: AsyncSession, document_id: str, backoff_minutes: list[int]) -> Fetched:
  """The `note_document_read_unavailable(p_document_id, p_backoff_minutes)` RPC: one reading of the document that the
  model provider did not answer, counted once its last wait is over; a row (failures, counted), or none when the
  document is gone."""
  return await fetch(
    session,
    """
      WITH cur AS (
        SELECT a.id, a.read_failures, a.read_retry_after, a.pages_read_at,
               -- When the last unanswered reading was noted: the end of its wait, less that wait.
               a.read_retry_after - make_interval(mins => coalesce(
                 b.p[least(greatest(a.read_failures, 1), cardinality(b.p))], 30)) AS last_noted_at
        FROM document_attachments a, (SELECT CAST(:backoff AS integer[]) AS p) b
        WHERE a.id = CAST(CAST(:d AS text) AS uuid)
        FOR UPDATE OF a
      ),
      next AS (
        SELECT cur.id,
               CASE
                 WHEN cur.read_retry_after IS NULL THEN 1
                 -- The last wait ended more than a day ago: a new episode.
                 WHEN cur.read_retry_after < now() - interval '1 day' THEN 1
                 -- Stamped after the last unanswered reading (a later pass got an answer): the row is broken, and this
                 -- is the first failure of a new one, not the next of the old.
                 WHEN cur.pages_read_at IS NOT NULL AND cur.pages_read_at > cur.last_noted_at THEN 1
                 ELSE cur.read_failures + 1
               END AS n
        FROM cur
        -- Inside the wait of the last one it is not counted: however often the document is tried meanwhile (the
        -- upload screen every 1.5 s, the worker every few minutes), five take the whole schedule.
        WHERE cur.read_retry_after IS NULL OR cur.read_retry_after <= now()
      ),
      noted AS (
        UPDATE document_attachments d
           SET read_failures = next.n,
               -- The wait of this failure; past the end of the list, its last entry. Half an hour when none was passed.
               read_retry_after = now() + make_interval(mins => coalesce(b.p[least(next.n, cardinality(b.p))], 30))
          FROM next, (SELECT CAST(:backoff AS integer[]) AS p) b
         WHERE d.id = next.id
        RETURNING d.read_failures
      )
      SELECT noted.read_failures AS failures, true AS counted FROM noted
      UNION ALL
      -- Not counted: the count as it stands, its wait unchanged.
      SELECT cur.read_failures, false FROM cur WHERE NOT EXISTS (SELECT 1 FROM next)
    """,
    {"d": document_id, "backoff": backoff_minutes},
  )


async def give_up_document_read(session: AsyncSession, document_id: str, read_error: str, *, write: bool) -> Fetched:
  """store.ts giveUp's conditional write: read_error set on a document nothing has been read from (pages_read_at still
  NULL), or, with `write` False, only whether it is still unread. The ids it found."""
  doc = "id = CAST(CAST(:d AS text) AS uuid) AND pages_read_at IS NULL"
  if write:
    return await fetch(session, f"UPDATE document_attachments SET read_error = :e WHERE {doc} RETURNING id", {"d": document_id, "e": read_error})
  return await fetch(session, f"SELECT id FROM document_attachments WHERE {doc}", {"d": document_id})


# scripts/backfill-arrivals.ts's reads (documents.script.02). Ids come back as text, as PostgREST answered them, so the
# planner's lookups and the arrival's json columns see strings.
_BACKFILL_INBOX_COLUMNS = """
  id::text AS id, company_id::text AS company_id, user_id::text AS user_id, source, document_id::text AS document_id, created_at,
  email_from, email_subject, email_received_at, email_body_text, resend_email_id, resend_attachment_id, raw_email_payload,
  whatsapp_message_id::text AS whatsapp_message_id, channel_context
"""


async def read_backfill_inbox_page(session: AsyncSession, *, offset: int, page_size: int, company_id: str | None) -> Fetched:
  """One page of invoice_inbox_items in id order, all companies' or one company's."""
  params: dict[str, Any] = {"n": page_size, "o": offset}
  where = ""
  if company_id:
    where = "WHERE company_id = CAST(:c AS uuid)"
    params["c"] = company_id
  return await fetch(session, f"SELECT {_BACKFILL_INBOX_COLUMNS} FROM invoice_inbox_items {where} ORDER BY id LIMIT :n OFFSET :o", params)


async def read_backfill_whatsapp_messages(session: AsyncSession, ids: list[str]) -> Fetched:
  return await fetch(
    session,
    """
    SELECT id::text AS id, wamid, body_text, raw_payload, created_at, phone_link_id::text AS phone_link_id, message_type, media_mime
      FROM whatsapp_messages WHERE id = ANY(CAST(:ids AS uuid[]))
    """,
    {"ids": ids},
  )


async def read_backfill_documents(session: AsyncSession, ids: list[str]) -> Fetched:
  return await fetch(
    session,
    """
    SELECT id::text AS id, storage_path, sha256_hash, mime_type, file_size_bytes, file_name, upload_source
      FROM document_attachments WHERE id = ANY(CAST(:ids AS uuid[]))
    """,
    {"ids": ids},
  )


async def read_dashboard_settings(session: AsyncSession, company_id: UUID) -> Fetched:
  """The company_settings fields the /inkorg page reads (the dashboard layout's getDashboardSettings): the sandbox flag, the
  stored legal form and the accounting method."""
  return await fetch(
    session,
    "SELECT is_sandbox, entity_type, accounting_method FROM company_settings WHERE company_id = CAST(:c AS uuid)",
    {"c": str(company_id)},
  )
