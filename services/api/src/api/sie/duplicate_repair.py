"""The reviewed repair of a file imported twice before the import jobs: the database functions stage_sie_duplicate_repair
and stop_sie_duplicate_repair (db_objects: import_export, python_service, at f55bc8614). Support runs them; no route does.

A repair is an import job of kind duplicate_repair that starts in its undo phase, holds its year and names each pair of
verifikat: the copy that stays and the copy to reverse, with the content and links they had when reviewed. The worker
reverses them through api.sie.job_writer.undo_sie_duplicate_repair_chunk."""

import re
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.journal_rpc import RpcError, as_rpc_error
from api.common.db.statement_timeout import function_statement_timeout
from api.sie.job_admission import DENIED, NOT_FOUND, is_administrator, lock_company, locked_period
from api.sie.job_rpc import CHANGED, INVALID, STALE, Id, Job, as_json, authorize, release_year, uid
from api.sie.job_writer import WRITER_TIMEOUT

_SHA256: Final = re.compile(r"[0-9a-f]{64}")

_ITEMS: Final = "jsonb_array_elements(CAST(:items AS jsonb))"

_BOUNDED: Final = """
  SELECT CASE WHEN jsonb_typeof(given) = 'array'
              THEN jsonb_array_length(given) BETWEEN 1 AND 5000 AND octet_length(given::text) <= 1000000 ELSE false END AS ok,
         encode(extensions.digest(given::text, 'sha256'), 'hex') AS hash
    FROM (SELECT CAST(:items AS jsonb) AS given) g
"""
_NOT_DUPLICATES: Final = f"""
  SELECT 1 FROM {_ITEMS} r
    LEFT JOIN journal_entries k ON k.id = (r->>'keepId')::uuid
    LEFT JOIN journal_entries d ON d.id = (r->>'reverseId')::uuid
   WHERE k.id IS NULL OR d.id IS NULL OR k.id = d.id OR k.company_id <> :c OR d.company_id <> :c
      OR k.fiscal_period_id <> :p OR d.fiscal_period_id <> :p
      OR k.source_type <> 'import' OR d.source_type <> 'import' OR k.status <> 'posted' OR d.status <> 'posted'
      OR k.import_batch_id IS NOT NULL OR d.import_batch_id IS NOT NULL
      OR k.source_voucher_series IS DISTINCT FROM d.source_voucher_series
      OR k.source_voucher_number IS DISTINCT FROM d.source_voucher_number
      OR k.source_voucher_series IS NULL OR k.source_voucher_number IS NULL
      OR jsonb_typeof(coalesce(r->'keepLinks', CAST('[]' AS jsonb))) <> 'array'
      OR jsonb_typeof(coalesce(r->'reverseLinks', CAST('[]' AS jsonb))) <> 'array'
      OR r->>'contentHash' IS NULL OR r->>'contentHash' !~ '^[a-f0-9]{{64}}$' LIMIT 1
"""
_OVERLAP: Final = f"""
  SELECT 1 FROM (SELECT r->>'keepId' AS id FROM {_ITEMS} r UNION ALL SELECT r->>'reverseId' FROM {_ITEMS} r) ids
   GROUP BY id HAVING count(*) > 1 LIMIT 1
"""
_INSERT_JOB: Final = """
  INSERT INTO sie_imports (company_id, user_id, execution_actor_id, filename, file_hash, sie_type, fiscal_period_id, fiscal_year_start, fiscal_year_end,
                           status, job_state, job_phase, job_kind, chunks_total, transactions_count, manifest)
  SELECT p.company_id, :a, :a, 'Granskad rättelse av dubbla SIE-verifikationer', :review, 4, p.id, p.period_start, p.period_end,
         'pending', 'undoing', 'undo', 'duplicate_repair', n, n,
         jsonb_build_object('reviewHash', CAST(:review AS text), 'itemsHash', CAST(:hash AS text), 'treatment', 'storno', 'approvedActor', CAST(:a AS uuid))
    FROM fiscal_periods p, jsonb_array_length(CAST(:items AS jsonb)) n WHERE p.id = :p
  RETURNING *
"""
_INSERT_ITEMS: Final = """
  INSERT INTO sie_duplicate_repair_items (import_id, company_id, user_id, ordinal, keep_entry_id, reverse_entry_id, content_hash, keep_links, reverse_links)
  SELECT :i, :c, :a, (ord - 1)::integer, (r->>'keepId')::uuid, (r->>'reverseId')::uuid, r->>'contentHash',
         coalesce(r->'keepLinks', CAST('[]' AS jsonb)), coalesce(r->'reverseLinks', CAST('[]' AS jsonb))
    FROM jsonb_array_elements(CAST(:items AS jsonb)) WITH ORDINALITY x(r, ord)
"""
_STOP_JOB: Final = """
  UPDATE sie_imports SET job_state = 'completed', status = 'completed', worker_id = NULL, lease_until = NULL, job_attempt = job_attempt + 1,
    next_attempt_at = NULL, error_message = NULL,
    job_result = jsonb_build_object('repairOutcome', 'stopped',
      'reversed', (SELECT count(*) FROM sie_duplicate_repair_items WHERE import_id = :i AND reversal_id IS NOT NULL),
      'cancelled', CAST(:cancelled AS integer), 'stoppedBy', CAST(:a AS uuid), 'stoppedAt', clock_timestamp(),
      'reason', CAST(:reason AS text), 'reviewHash', CAST(:review AS text))
   WHERE id = :i RETURNING *
"""


async def _one(session: AsyncSession, statement: str, **params: Any) -> dict[str, Any] | None:
  row = (await session.execute(text(statement), params)).mappings().first()
  return None if row is None else dict(row)


async def _authorize_administrator(session: AsyncSession, company_id: Id, actor: Id) -> None:
  await authorize(session, company_id, actor)
  if not await is_administrator(session, uid(company_id), uid(actor)):
    raise RpcError("SIE reversal requires company owner or administrator", DENIED)


@as_rpc_error
async def stage_sie_duplicate_repair(
  session: AsyncSession, company_id: Id, actor: Id, period_id: Id, review_hash: str | None, items: list[dict[str, Any]]
) -> Job:
  """`stage_sie_duplicate_repair(p_company_id, p_actor, p_period_id, p_review_hash, p_items)`: queue the repair of
  `items` (`{keepId, reverseId, contentHash, keepLinks, reverseLinks}`), or answer the job this review already staged."""
  await _authorize_administrator(session, company_id, actor)
  async with function_statement_timeout(session, WRITER_TIMEOUT):
    return await _stage(session, company_id, actor, period_id, review_hash, as_json(items))


async def _stage(session: AsyncSession, company_id: Id, actor: Id, period_id: Id, review_hash: str | None, items: str) -> Job:
  company, asker, period = uid(company_id), uid(actor), uid(period_id)
  given = await _one(session, _BOUNDED, items=items)
  assert given is not None
  if review_hash is None or not _SHA256.fullmatch(review_hash) or not given["ok"]:
    raise RpcError("Invalid bounded SIE repair review", INVALID)
  await lock_company(session, company)
  staged = await _one(
    session,
    "SELECT * FROM sie_imports WHERE company_id = :c AND fiscal_period_id = :p AND job_kind = 'duplicate_repair' AND file_hash = :review",
    c=company,
    p=period,
    review=review_hash,
  )
  if staged is not None:
    if (staged["manifest"] or {}).get("itemsHash") != given["hash"]:
      raise RpcError("SIE repair retry changed the approved scope", CHANGED)
    return staged
  year = await locked_period(session, company, period)
  if year is None or year["is_closed"] or year["locked_at"] is not None or year["import_hold"] is not None:
    raise RpcError("SIE repair needs an open unheld fiscal period", STALE)
  unfinished = "SELECT 1 FROM sie_imports WHERE company_id = :c AND job_state NOT IN ('completed', 'undone', 'failed') LIMIT 1"
  if await _one(session, unfinished, c=company) is not None:
    raise RpcError("Another SIE execution is unfinished", STALE)
  if await _one(session, _NOT_DUPLICATES, items=items, c=company, p=period) is not None:
    raise RpcError("SIE repair requires exact legacy duplicate identities in one company and period", INVALID)
  if await _one(session, _OVERLAP, items=items) is not None:
    raise RpcError("SIE repair pairs overlap", INVALID)
  job = await _one(session, _INSERT_JOB, a=asker, review=review_hash, hash=given["hash"], items=items, p=period)
  assert job is not None
  await session.execute(text(_INSERT_ITEMS), {"i": job["id"], "c": company, "a": asker, "items": items})
  await session.execute(text("UPDATE fiscal_periods SET import_hold = :i WHERE id = :p"), {"i": job["id"], "p": period})
  return job


@as_rpc_error
async def stop_sie_duplicate_repair(session: AsyncSession, company_id: Id, import_id: Id, actor: Id, review_hash: str | None, reason: str | None) -> Job:
  """`stop_sie_duplicate_repair(p_company_id, p_import_id, p_actor, p_review_hash, p_reason)`: end the repair where it
  stands. What it reversed stays reversed, the rest is cancelled and the year released; a finished one is answered as it is."""
  await _authorize_administrator(session, company_id, actor)
  async with function_statement_timeout(session, WRITER_TIMEOUT):
    return await _stop(session, company_id, import_id, actor, review_hash, (reason or "").strip(" "))


async def _stop(session: AsyncSession, company_id: Id, import_id: Id, actor: Id, review_hash: str | None, reason: str) -> Job:
  if not 10 <= len(reason) <= 2000:
    raise RpcError("An explicit repair stop reason is required", INVALID)
  company, job_id = uid(company_id), uid(import_id)
  # Waits behind the current chunk, then takes the job from its worker.
  await lock_company(session, company)
  job = await _one(session, "SELECT * FROM sie_imports WHERE id = :i AND company_id = :c FOR UPDATE", i=job_id, c=company)
  if job is None or job["job_kind"] != "duplicate_repair":
    raise RpcError("Reviewed repair not found", NOT_FOUND)
  if (job["manifest"] or {}).get("reviewHash") != review_hash:
    raise RpcError("Repair stop must name the exact approved review", INVALID)
  if job["job_state"] in ("completed", "undone"):
    return job
  held = "SELECT 1 FROM fiscal_periods WHERE id = :p AND import_hold = :i FOR UPDATE"
  if await _one(session, held, p=job["fiscal_period_id"], i=job_id) is None:
    raise RpcError("Repair hold missing", STALE)
  cancelled = await session.execute(
    text("UPDATE sie_duplicate_repair_items SET cancelled_at = clock_timestamp() WHERE import_id = :i AND reversal_id IS NULL AND cancelled_at IS NULL"),
    {"i": job_id},
  )
  stopped = await _one(session, _STOP_JOB, i=job_id, a=uid(actor), reason=reason, review=review_hash, cancelled=cancelled.rowcount)  # type: ignore[attr-defined]
  assert stopped is not None
  await release_year(session, stopped)
  return stopped
