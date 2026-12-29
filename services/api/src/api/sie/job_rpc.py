"""The state machine of the SIE import job as the database functions of the same names kept it (db_objects:
import_export, python_service; migrations 20260911140515 to 20261122224500): the lease, the claim, the preparation's
checkpoints, a run's failures and the job's completion. The chunks that write the ledger are api.sie.job_writer's.

Each function runs in the caller's transaction, in a savepoint. A refusal raises RpcError with the SQL's message and
SQLSTATE. The advisory locks are the transaction's, so the worker ends it after every step."""

from collections.abc import Mapping
from typing import Any, Final, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.sie_execution import SieExecutionDenied, authorize_sie_execution
from api.bookkeeping.journal_rpc import RpcError, as_rpc_error
from api.common.js_json import js_stringify, to_js_value
from api.dimensions.ensure import ensure_company_dimensions

type Id = UUID | str
type Job = dict[str, Any]

STALE: Final = "55000"
INVALID: Final = "22023"
CHANGED: Final = "23505"

COMPANY_LOCK: Final = "hashtextextended('sie-company:' || CAST(CAST(:c AS uuid) AS text), 0)"

# How far a job has come (sie_job_progress): a run that ends where it started has moved nothing.
_PROGRESS: Final = """
  concat_ws('/', j.job_phase, j.chunks_done, j.prepared_through,
    (SELECT count(*) FROM sie_import_chunks p WHERE p.import_id = j.id),
    (SELECT count(*) FROM sie_import_chunks p WHERE p.import_id = j.id AND p.state = 'completed'))
"""

_ACTOR_WRITES: Final = """
  EXISTS (SELECT 1 FROM company_members m WHERE m.company_id = j.company_id
           AND m.user_id = coalesce(j.execution_actor_id, j.user_id) AND m.role <> 'viewer')
"""

# Unfinished, unleased, due and holding its year.
_CLAIMABLE: Final = """
  j.job_state NOT IN ('completed', 'undone', 'failed')
  AND (j.lease_until IS NULL OR j.lease_until <= clock_timestamp())
  AND (j.next_attempt_at IS NULL OR j.next_attempt_at <= clock_timestamp())
  AND EXISTS (SELECT 1 FROM fiscal_periods p WHERE p.id = j.fiscal_period_id AND p.company_id = j.company_id AND p.import_hold = j.id)
"""

_BACKOFF: Final = "clock_timestamp() + make_interval(secs => least(3600, 15 * power(2, least(consecutive_failures, 8)))::integer)"


def uid(value: Id) -> UUID:
  return value if isinstance(value, UUID) else UUID(str(value))


def as_json(value: Any) -> str:
  """A JSON argument as supabase-js sent it."""
  return js_stringify(to_js_value(value))


def job_actor(job: Mapping[str, Any]) -> UUID:
  return job["execution_actor_id"] or job["user_id"]


async def _run(session: AsyncSession, statement: str, **params: Any) -> Any:
  return await session.execute(text(statement), params)


async def _row(session: AsyncSession, statement: str, **params: Any) -> Job | None:
  row = (await _run(session, statement, **params)).mappings().first()
  return None if row is None else dict(row)


async def authorize(session: AsyncSession, company_id: Id, actor: Id | None) -> None:
  """`authorize_sie_execution`, refused as the functions that call it refuse."""
  try:
    await authorize_sie_execution(session, uid(company_id), None if actor is None else uid(actor))
  except SieExecutionDenied as denied:
    raise RpcError(str(denied), denied.sqlstate) from None


async def lock_sie_execution(session: AsyncSession, company_id: Id, import_id: Id, worker_id: Id | None, attempt: int | None) -> Job:
  """`lock_sie_execution`: the job's row, locked for this step, when `worker_id` still holds its lease on this attempt and
  the job its fiscal year; the lease is extended. The company's lock comes first."""
  company, job_id = uid(company_id), uid(import_id)
  await _run(session, f"SELECT pg_advisory_xact_lock({COMPANY_LOCK})", c=company)
  job = await _row(session, "SELECT * FROM sie_imports WHERE id = :i AND company_id = :c FOR UPDATE", i=job_id, c=company)
  if job is None or job["job_state"] is None:
    raise RpcError("SIE execution not found", "P0002")
  await authorize(session, company, job_actor(job))
  # clock_timestamp(), not the transaction's now(): the wait for the locks above may have outlived the lease.
  leased = await _row(
    session,
    "SELECT 1 FROM sie_imports WHERE id = :i AND worker_id = CAST(:w AS uuid) AND job_attempt = CAST(:a AS integer) AND lease_until > clock_timestamp()",
    i=job_id,
    w=None if worker_id is None else str(worker_id),
    a=attempt,
  )
  if leased is None:
    raise RpcError("SIE worker lease or attempt is stale", STALE)
  held = "SELECT 1 FROM fiscal_periods WHERE id = :p AND company_id = :c AND import_hold = :i FOR UPDATE"
  if await _row(session, held, p=job["fiscal_period_id"], c=company, i=job_id) is None:
    raise RpcError("SIE import hold missing", STALE)
  await _run(session, "UPDATE sie_imports SET lease_until = clock_timestamp() + interval '2 minutes' WHERE id = :i", i=job_id)
  return job


async def release_year(session: AsyncSession, job: Mapping[str, Any]) -> None:
  await _run(
    session,
    "UPDATE fiscal_periods SET import_hold = NULL WHERE id = :p AND company_id = :c AND import_hold = :i",
    p=job["fiscal_period_id"],
    c=job["company_id"],
    i=job["id"],
  )


# ── Claims ───────────────────────────────────────────────────────────


@as_rpc_error
async def claim_sie_import_job(session: AsyncSession, worker_id: Id, import_id: Id | None = None) -> Job | None:
  """`claim_sie_import_job(p_worker_id, p_import_id)`: the oldest due job, or `import_id` alone, leased to `worker_id` for
  two minutes under its next attempt. At most two jobs run at a time on the platform. The claim marks where the job
  stood (claim_mark), so the stall sweep can tell that a run moved nothing."""
  if not worker_id:
    raise RpcError("Worker identity required")
  await _run(session, "SELECT pg_advisory_xact_lock(hashtextextended('sie-platform-claim', 0))")
  running = await session.scalar(
    text("SELECT count(*) FROM sie_imports WHERE lease_until > clock_timestamp() AND job_state NOT IN ('completed', 'undone', 'failed')")
  )
  if (running or 0) >= 2:
    return None
  found = await _row(
    session,
    f"""SELECT j.id, j.company_id FROM sie_imports j
         WHERE {_CLAIMABLE} AND (CAST(:i AS uuid) IS NULL OR j.id = CAST(:i AS uuid)) AND {_ACTOR_WRITES}
         ORDER BY j.created_at FOR UPDATE OF j SKIP LOCKED LIMIT 1""",
    i=None if import_id is None else str(import_id),
  )
  if found is None or not await _try_company_lock(session, found["company_id"]):
    return None
  return await _row(
    session,
    f"""UPDATE sie_imports j SET worker_id = :w, lease_until = clock_timestamp() + interval '2 minutes', job_attempt = j.job_attempt + 1,
          job_state = CASE j.job_phase WHEN 'prepare' THEN 'preparing' WHEN 'undo' THEN 'undoing' WHEN 'finalize' THEN 'finalizing' ELSE 'running' END,
          claim_mark = {_PROGRESS} || '@' || (j.job_attempt + 1)
         WHERE j.id = :i RETURNING j.*""",
    w=uid(worker_id),
    i=found["id"],
  )


async def _try_company_lock(session: AsyncSession, company_id: UUID) -> bool:
  """Without waiting: a committing worker holds the company for its whole step, and waiting here could deadlock with it."""
  return bool(await session.scalar(text(f"SELECT pg_try_advisory_xact_lock({COMPANY_LOCK})"), {"c": company_id}))


_LEFT_FAILED: Final = "Personen som startade importen har inte längre skrivbehörighet i företaget."
_LEFT_PAUSED: Final = _LEFT_FAILED + " En ägare eller administratör kan trycka Fortsätt eller Ångra import."
_STUCK_FAILED: Final = "Importen kom inte vidare efter upprepade försök och har avbrutits."
_STUCK_PAUSED: Final = "Importen kom inte vidare efter upprepade försök och har pausats. Tryck Fortsätt för ett nytt försök eller Ångra import."
_STUCK_RETRYING: Final = "Importen kom inte vidare vid senaste försöket och försöker igen automatiskt."
_MAX_FAILURES: Final = 32

_FAIL_JOB: Final = """
  UPDATE sie_imports SET job_state = 'failed', status = 'failed', consecutive_failures = consecutive_failures + 1,
    error_message = :message, worker_id = NULL, lease_until = NULL, job_attempt = job_attempt + 1, next_attempt_at = NULL
   WHERE id = :i RETURNING *
"""
_PAUSE_JOB: Final = """
  UPDATE sie_imports SET job_state = 'paused', consecutive_failures = consecutive_failures + 1,
    error_message = :message, worker_id = NULL, lease_until = NULL, job_attempt = job_attempt + 1,
    next_attempt_at = CAST('infinity' AS timestamptz)
   WHERE id = :i RETURNING *
"""
_RETRY_JOB: Final = f"""
  UPDATE sie_imports SET consecutive_failures = consecutive_failures + 1,
    job_state = CASE WHEN consecutive_failures >= 2 THEN 'paused' ELSE 'reconciling' END,
    error_message = :message, worker_id = NULL, lease_until = NULL, job_attempt = job_attempt + 1, next_attempt_at = {_BACKOFF}
   WHERE id = :i RETURNING *
"""


@as_rpc_error
async def sweep_stalled_sie_import_jobs(session: AsyncSession) -> list[dict[str, Any]]:
  """`sweep_stalled_sie_import_jobs()`: count a stall for every due job whose last run ended without moving it, or whose
  actor may no longer write to the company, which no claim takes. A stall spends the budget and backoff a thrown step
  does; the 32nd, or an actor who left, stops the job: failed, its year released, when it booked nothing, else paused.
  Serialised with the claims."""
  await _run(session, "SELECT pg_advisory_xact_lock(hashtextextended('sie-platform-claim', 0))")
  seen: list[UUID] = []
  outcomes: list[dict[str, Any]] = []
  while True:
    job = await _row(
      session,
      f"""SELECT j.*, NOT {_ACTOR_WRITES} AS actor_left,
                 j.job_kind = 'import' AND j.job_phase IN ('prepare', 'vouchers')
                   AND NOT EXISTS (SELECT 1 FROM journal_entries e WHERE e.import_batch_id = j.id) AS failable
            FROM sie_imports j
           WHERE {_CLAIMABLE} AND NOT (j.id = ANY(CAST(:seen AS uuid[])))
             AND (NOT {_ACTOR_WRITES} OR j.claim_mark = ({_PROGRESS} || '@' || j.job_attempt))
           ORDER BY j.created_at FOR UPDATE OF j SKIP LOCKED LIMIT 1""",
      seen=seen,
    )
    if job is None:
      return outcomes
    seen.append(job["id"])
    if not await _try_company_lock(session, job["company_id"]):
      continue
    left = job["actor_left"]
    reason = "actor_not_member" if left else "yielded_without_progress" if job["worker_id"] is None else "lease_lapsed"
    outcome: Literal["failed", "paused", "retrying"]
    if not left and job["consecutive_failures"] + 1 < _MAX_FAILURES:
      outcome, statement, message = "retrying", _RETRY_JOB, _STUCK_RETRYING
    elif job["failable"]:
      outcome, statement = "failed", _FAIL_JOB
      message = f"{_LEFT_FAILED if left else _STUCK_FAILED} Inga verifikationer bokfördes. Starta en ny import."
    else:
      outcome, statement, message = "paused", _PAUSE_JOB, _LEFT_PAUSED if left else _STUCK_PAUSED
    after = await _row(session, statement, i=job["id"], message=message)
    assert after is not None
    if outcome == "failed":
      await release_year(session, after)
    outcomes.append(
      {
        "importId": str(after["id"]),
        "companyId": str(after["company_id"]),
        "jobKind": after["job_kind"],
        "phase": after["job_phase"],
        "state": after["job_state"],
        "outcome": outcome,
        "reason": reason,
        "consecutiveFailures": after["consecutive_failures"],
        "attempt": after["job_attempt"],
        "holdReleased": outcome == "failed",
      }
    )


@as_rpc_error
async def yield_sie_import_job(session: AsyncSession, company_id: Id, import_id: Id, worker_id: Id, attempt: int) -> None:
  """`yield_sie_import_job`: give the lease back; the next run goes on where this one stopped."""
  await lock_sie_execution(session, company_id, import_id, worker_id, attempt)
  await _run(session, "UPDATE sie_imports SET worker_id = NULL, lease_until = NULL WHERE id = :i", i=uid(import_id))


@as_rpc_error
async def record_sie_job_failure(session: AsyncSession, company_id: Id, import_id: Id, worker_id: Id, attempt: int, error: str) -> None:
  """`record_sie_job_failure`: a step raised. The job is tried again after a doubling wait of at most an hour, shown as
  paused from the third failure, and not at all after the 32nd."""
  await lock_sie_execution(session, company_id, import_id, worker_id, attempt)
  await _run(
    session,
    f"""UPDATE sie_imports SET consecutive_failures = consecutive_failures + 1,
          job_state = CASE WHEN consecutive_failures >= 2 THEN 'paused' ELSE 'reconciling' END,
          error_message = left(:e, 2000), worker_id = NULL, lease_until = NULL, job_attempt = job_attempt + 1,
          next_attempt_at = CASE WHEN consecutive_failures + 1 >= {_MAX_FAILURES} THEN CAST('infinity' AS timestamptz) ELSE {_BACKOFF} END
         WHERE id = :i""",
    e=error,
    i=uid(import_id),
  )


@as_rpc_error
async def fail_sie_preparation(session: AsyncSession, company_id: Id, import_id: Id, worker_id: Id, attempt: int, reason: str) -> None:
  """`fail_sie_preparation`: the file cannot be imported. Nothing is booked, so the job fails and gives its year back."""
  job = await lock_sie_execution(session, company_id, import_id, worker_id, attempt)
  if job["job_phase"] != "prepare" or await _has_entries(session, job["id"]):
    raise RpcError("A SIE job with booked entries cannot be failed")
  await _run(
    session,
    "UPDATE sie_imports SET job_state = 'failed', status = 'failed', error_message = left(:r, 2000), worker_id = NULL, lease_until = NULL WHERE id = :i",
    r=reason,
    i=job["id"],
  )
  await release_year(session, job)


@as_rpc_error
async def stop_sie_import_job(
  session: AsyncSession, company_id: Id, import_id: Id, worker_id: Id, attempt: int, reason: str | None
) -> Literal["failed", "paused"]:
  """`stop_sie_import_job`: end a run no retry can pass. A job that booked nothing fails and gives its year back; one with
  booked verifikat is paused with no automatic attempt and keeps its hold for Ångra."""
  stripped = (reason or "").strip(" ")
  if not stripped:
    raise RpcError("A stop reason is required", INVALID)
  job = await lock_sie_execution(session, company_id, import_id, worker_id, attempt)
  if job["job_kind"] == "import" and job["job_phase"] in ("prepare", "vouchers") and not await _has_entries(session, job["id"]):
    await _run(session, _FAIL_JOB, i=job["id"], message=f"{stripped} Inga verifikationer bokfördes."[:2000])
    await release_year(session, job)
    return "failed"
  await _run(session, _PAUSE_JOB, i=job["id"], message=f"{stripped} Det som bokfördes tas bort med Ångra import."[:2000])
  return "paused"


async def _has_entries(session: AsyncSession, import_id: UUID) -> bool:
  return await _row(session, "SELECT 1 FROM journal_entries WHERE import_batch_id = :i LIMIT 1", i=import_id) is not None


# ── Preparation ──────────────────────────────────────────────────────

_INVALID_VOUCHERS: Final = """
  SELECT jsonb_array_length(CAST(:payload AS jsonb)) > 200
      OR (SELECT coalesce(sum(jsonb_array_length(e->'lines')), 0) FROM jsonb_array_elements(CAST(:payload AS jsonb)) e
           WHERE jsonb_typeof(e->'lines') = 'array') > 2000
      OR EXISTS (SELECT 1 FROM jsonb_array_elements(CAST(:payload AS jsonb)) e
                  WHERE jsonb_typeof(e->'lines') IS DISTINCT FROM 'array'
                     OR e->>'sieImportId' IS DISTINCT FROM CAST(CAST(:i AS uuid) AS text)
                     OR e->>'sourceOrdinal' IS NULL OR (e->>'sourceOrdinal')::integer < 0
                     OR coalesce(e->>'sourceType', '') NOT IN ('import', 'opening_balance'))
"""


@as_rpc_error
async def save_sie_import_chunk(
  session: AsyncSession, company_id: Id, import_id: Id, worker_id: Id, attempt: int, phase: str, chunk_no: int, payload: Any
) -> None:
  """`save_sie_import_chunk`: store one prepared chunk. Saving the same chunk again changes nothing; another payload under
  its number is refused."""
  job = await lock_sie_execution(session, company_id, import_id, worker_id, attempt)
  sent = as_json(payload)
  if (
    job["job_phase"] != "prepare"
    or phase not in ("prepare", "vouchers", "finalize")
    or chunk_no < 0
    or not isinstance(payload, list)
    or await session.scalar(text("SELECT octet_length(CAST(CAST(:payload AS jsonb) AS text))"), {"payload": sent}) > 1_200_000
  ):
    raise RpcError("Invalid SIE preparation checkpoint", INVALID)
  if phase != "prepare" and await session.scalar(text(_INVALID_VOUCHERS), {"payload": sent, "i": job["id"]}):
    raise RpcError("SIE chunk exceeds its limits or has invalid provenance", INVALID)
  payload_hash = await session.scalar(text("SELECT encode(extensions.digest(CAST(CAST(:payload AS jsonb) AS text), 'sha256'), 'hex')"), {"payload": sent})
  existing = await _row(
    session, "SELECT payload_hash FROM sie_import_chunks WHERE import_id = :i AND phase = :phase AND chunk_no = :n", i=job["id"], phase=phase, n=chunk_no
  )
  if existing is not None:
    if existing["payload_hash"] != payload_hash:
      raise RpcError("SIE preparation retry changed payload", CHANGED)
    return
  await _run(
    session,
    """INSERT INTO sie_import_chunks (import_id, company_id, user_id, phase, chunk_no, payload, payload_hash)
       VALUES (:i, :c, :u, :phase, :n, CAST(:payload AS jsonb), :hash)""",
    i=job["id"],
    c=job["company_id"],
    u=job["user_id"],
    phase=phase,
    n=chunk_no,
    payload=sent,
    hash=payload_hash,
  )


@as_rpc_error
async def checkpoint_sie_preparation(
  session: AsyncSession, company_id: Id, import_id: Id, worker_id: Id, attempt: int, manifest: Mapping[str, Any], position: int
) -> None:
  """`checkpoint_sie_preparation`: how far the preparation has come and its running totals. The approved input and the
  year's earlier activity are the job's from the start and never change."""
  job = await lock_sie_execution(session, company_id, import_id, worker_id, attempt)
  saved = (
    await _run(
      session,
      """UPDATE sie_imports SET manifest = CAST(:m AS jsonb), prepared_through = :n
          WHERE id = :i AND job_phase = 'prepare' AND :n >= prepared_through
            AND CAST(:m AS jsonb)->'input' IS NOT DISTINCT FROM manifest->'input'
            AND CAST(:m AS jsonb)->'prior_activity' IS NOT DISTINCT FROM manifest->'prior_activity'
            AND octet_length(CAST(CAST(:m AS jsonb) AS text)) <= 1000000""",
      m=as_json(manifest),
      n=position,
      i=job["id"],
    )
  ).rowcount
  if not saved:
    raise RpcError("Invalid SIE preparation progress")


@as_rpc_error
async def seal_sie_import_preparation(
  session: AsyncSession, company_id: Id, import_id: Id, worker_id: Id, attempt: int, manifest: Mapping[str, Any], chunks_total: int
) -> None:
  """`seal_sie_import_preparation`: every voucher chunk is saved, so the job moves on to writing them (or, without
  vouchers, to finalizing). Sealing a sealed job changes nothing."""
  job = await lock_sie_execution(session, company_id, import_id, worker_id, attempt)
  if job["job_phase"] != "prepare":
    return
  numbers = list(
    await session.scalars(text("SELECT chunk_no FROM sie_import_chunks WHERE import_id = :i AND phase = 'vouchers' ORDER BY chunk_no"), {"i": job["id"]})
  )
  if numbers != list(range(chunks_total)):
    raise RpcError("SIE preparation is incomplete", STALE)
  sealed = (
    await _run(
      session,
      """UPDATE sie_imports SET chunks_total = :n, manifest = CAST(:m AS jsonb),
            job_phase = CASE WHEN :n = 0 THEN 'finalize' ELSE 'vouchers' END, job_state = CASE WHEN :n = 0 THEN 'finalizing' ELSE 'running' END
          WHERE id = :i AND jsonb_typeof(CAST(:m AS jsonb)) = 'object' AND CAST(:m AS jsonb)->'input' IS NOT DISTINCT FROM manifest->'input'""",
      n=chunks_total,
      m=as_json(manifest),
      i=job["id"],
    )
  ).rowcount
  if not sealed:
    raise RpcError("SIE approved input changed", "23514")


@as_rpc_error
async def set_sie_import_audit_mode(session: AsyncSession, company_id: Id, import_id: Id, worker_id: Id, attempt: int, mode: str) -> None:
  """`set_sie_import_audit_mode`: one audit row per verifikat ('full'), or one compact row per chunk ('chunk'). Chosen
  before the first verifikat and kept in the manifest."""
  job = await lock_sie_execution(session, company_id, import_id, worker_id, attempt)
  if job["job_phase"] != "prepare" or job["transactions_count"] != 0 or mode not in ("full", "chunk"):
    raise RpcError("SIE audit mode must be chosen before journal writes", STALE)
  await _run(
    session,
    "UPDATE sie_imports SET audit_mode = :mode, manifest = manifest || jsonb_build_object('auditMode', CAST(:mode AS text)) WHERE id = :i",
    mode=mode,
    i=job["id"],
  )


# ── Accounts, dimensions and names ───────────────────────────────────

_PREPARE_KINDS: Final = ("accounts", "dimensions", "dimension_values")
_FINALIZE_KINDS: Final = ("mappings", "account_names", "vat_defaults", "no_documents")

_INSERT_ACCOUNTS: Final = """
  INSERT INTO chart_of_accounts (company_id, user_id, account_number, account_name, account_class, account_group, account_type,
    normal_balance, sru_code, k2_excluded, plan_type, is_active, is_system_account, description, sort_order, default_vat_treatment, default_vat_rate)
  SELECT :c, :u, r.account_number, r.account_name, r.account_class, r.account_group, r.account_type, r.normal_balance, r.sru_code,
         coalesce(r.k2_excluded, false), 'full_bas', true, false, r.description, r.sort_order, r.default_vat_treatment, r.default_vat_rate
    FROM jsonb_populate_recordset(NULL::chart_of_accounts, CAST(:payload AS jsonb)) r
  ON CONFLICT (company_id, account_number) DO NOTHING
"""
_INSERT_DIMENSIONS: Final = """
  INSERT INTO dimensions (company_id, sie_dim_no, parent_sie_dim_no, name, resets_annually, created_by_import_id)
  SELECT :c, r.sie_dim_no, r.parent_sie_dim_no, r.name, r.sie_dim_no <> 6, :i
    FROM jsonb_populate_recordset(NULL::dimensions, CAST(:payload AS jsonb)) r
  ON CONFLICT (company_id, sie_dim_no) DO NOTHING
"""
_MISSING_DIMENSION: Final = """
  SELECT 1 FROM jsonb_array_elements(CAST(:payload AS jsonb)) r
   WHERE NOT EXISTS (SELECT 1 FROM dimensions d WHERE d.company_id = :c AND d.sie_dim_no = (r->>'sie_dim_no')::integer)
   LIMIT 1
"""
_INSERT_VALUES: Final = """
  INSERT INTO dimension_values (company_id, dimension_id, code, name, created_by_import_id)
  SELECT :c, d.id, r->>'code', r->>'name', :i FROM jsonb_array_elements(CAST(:payload AS jsonb)) r
    JOIN dimensions d ON d.company_id = :c AND d.sie_dim_no = (r->>'sie_dim_no')::integer
  ON CONFLICT (company_id, dimension_id, code) DO NOTHING
"""
_UPSERT_MAPPINGS: Final = """
  INSERT INTO sie_account_mappings (company_id, user_id, source_account, source_name, target_account, confidence, match_type)
  SELECT :c, :u, r.source_account, r.source_name, r.target_account, r.confidence, r.match_type
    FROM jsonb_populate_recordset(NULL::sie_account_mappings, CAST(:payload AS jsonb)) r
  ON CONFLICT (company_id, source_account) DO UPDATE SET user_id = EXCLUDED.user_id, source_name = EXCLUDED.source_name,
    target_account = EXCLUDED.target_account, confidence = EXCLUDED.confidence, match_type = EXCLUDED.match_type
"""
# What each statement below changes is read first: the undo restores it where it still stands.
_RENAMED: Final = """
  SELECT jsonb_build_object('renamed', coalesce(jsonb_agg(jsonb_build_object(
           'accountNumber', a.account_number, 'from', a.account_name, 'to', r->>'name')), CAST('[]' AS jsonb)))
    FROM jsonb_array_elements(CAST(:payload AS jsonb)) r
    JOIN chart_of_accounts a ON a.company_id = :c AND a.account_number = r->>'account_number'
   WHERE a.account_name IS DISTINCT FROM r->>'name'
"""
_RENAME: Final = """
  UPDATE chart_of_accounts a SET account_name = r->>'name' FROM jsonb_array_elements(CAST(:payload AS jsonb)) r
   WHERE a.company_id = :c AND a.account_number = r->>'account_number' AND a.account_name IS DISTINCT FROM r->>'name'
"""
_VAT_CHANGED: Final = """
  SELECT jsonb_build_object('vatDefaults', coalesce(jsonb_agg(jsonb_build_object(
           'accountNumber', a.account_number, 'fromTreatment', a.default_vat_treatment, 'fromRate', a.default_vat_rate,
           'toTreatment', r->>'treatment', 'toRate', (r->>'rate')::numeric)), CAST('[]' AS jsonb)))
    FROM jsonb_array_elements(CAST(:payload AS jsonb)) r
    JOIN chart_of_accounts a ON a.company_id = :c AND a.account_number = r->>'account_number'
   WHERE a.default_vat_treatment IS DISTINCT FROM r->>'treatment' OR a.default_vat_rate IS DISTINCT FROM (r->>'rate')::numeric
"""
_SET_VAT: Final = """
  UPDATE chart_of_accounts a SET default_vat_treatment = r->>'treatment', default_vat_rate = (r->>'rate')::numeric
    FROM jsonb_array_elements(CAST(:payload AS jsonb)) r WHERE a.company_id = :c AND a.account_number = r->>'account_number'
"""
# Only this import's own verifikat, whatever the payload names.
_NO_DOCUMENTS: Final = """
  INSERT INTO journal_entry_no_doc_required (journal_entry_id, company_id, user_id, reason)
  SELECT id, :c, :u, 'Importerat från tidigare bokföringssystem' FROM journal_entries
   WHERE company_id = :c AND import_batch_id = :i AND source_type = 'import' AND status = 'posted'
     AND id IN (SELECT (r->>'id')::uuid FROM jsonb_array_elements(CAST(:payload AS jsonb)) r)
  ON CONFLICT (journal_entry_id) DO NOTHING
"""


@as_rpc_error
async def apply_sie_import_metadata(
  session: AsyncSession, company_id: Id, import_id: Id, worker_id: Id, attempt: int, chunk_no: int, kind: str, payload: list[dict[str, Any]]
) -> dict[str, Any]:
  """`apply_sie_import_metadata`: one step of at most 100 accounts, dimensions, values, mappings, names, VAT defaults or
  verifikat without underlag, with its receipt. The same step again answers the receipt; another payload under its number
  is refused. Dimensions are switched on when the file brings values, not for one that only declares dimensions."""
  job = await lock_sie_execution(session, company_id, import_id, worker_id, attempt)
  sent = as_json(payload)
  measured = await _row(
    session,
    """SELECT octet_length(CAST(CAST(:payload AS jsonb) AS text)) AS size,
              encode(extensions.digest(CAST(jsonb_build_array(CAST(:kind AS text), CAST(:payload AS jsonb)) AS text), 'sha256'), 'hex') AS hash""",
    payload=sent,
    kind=kind,
  )
  assert measured is not None
  if kind not in (*_PREPARE_KINDS, *_FINALIZE_KINDS) or chunk_no < 0 or not isinstance(payload, list) or len(payload) > 100 or measured["size"] > 1_000_000:
    raise RpcError("Invalid SIE metadata checkpoint", INVALID)
  if job["job_phase"] != ("prepare" if kind in _PREPARE_KINDS else "finalize"):
    raise RpcError("SIE metadata in wrong phase", STALE)
  done = await _row(
    session,
    "SELECT payload_hash, result FROM sie_import_chunks WHERE import_id = :i AND phase = 'prepare' AND chunk_no = :n FOR UPDATE",
    i=job["id"],
    n=chunk_no,
  )
  if done is not None:
    if done["payload_hash"] != measured["hash"]:
      raise RpcError("SIE metadata retry changed payload", CHANGED)
    return done["result"]

  result = await _apply_metadata(session, job, kind, payload, sent)
  await _run(
    session,
    """INSERT INTO sie_import_chunks (import_id, company_id, user_id, phase, chunk_no, payload, payload_hash, state, result, completed_at)
       VALUES (:i, :c, :u, 'prepare', :n, jsonb_build_array(CAST(:kind AS text), CAST(:payload AS jsonb)), :hash, 'completed', CAST(:result AS jsonb),
               clock_timestamp())""",
    i=job["id"],
    c=job["company_id"],
    u=job_actor(job),
    n=chunk_no,
    kind=kind,
    payload=sent,
    hash=measured["hash"],
    result=as_json(result),
  )
  return result


async def _apply_metadata(session: AsyncSession, job: Job, kind: str, payload: list[dict[str, Any]], sent: str) -> dict[str, Any]:
  company, actor, import_id = job["company_id"], job_actor(job), job["id"]
  if kind == "accounts":
    return {"created": (await _run(session, _INSERT_ACCOUNTS, c=company, u=actor, payload=sent)).rowcount}
  if kind == "dimensions":
    await ensure_company_dimensions(session, company)
    return {"created": (await _run(session, _INSERT_DIMENSIONS, c=company, i=import_id, payload=sent)).rowcount}
  if kind == "dimension_values":
    if await _row(session, _MISSING_DIMENSION, c=company, payload=sent) is not None:
      raise RpcError("SIE dimension missing")
    created = (await _run(session, _INSERT_VALUES, c=company, i=import_id, payload=sent)).rowcount
    if payload:
      await _run(session, "UPDATE company_settings SET dimensions_enabled = true WHERE company_id = :c AND NOT dimensions_enabled", c=company)
    return {"created": created}
  if kind == "mappings":
    await _run(session, _UPSERT_MAPPINGS, c=company, u=actor, payload=sent)
    return {}
  if kind == "no_documents":
    await _run(session, _NO_DOCUMENTS, c=company, u=actor, i=import_id, payload=sent)
    return {}
  before, change = (_RENAMED, _RENAME) if kind == "account_names" else (_VAT_CHANGED, _SET_VAT)
  result = await session.scalar(text(before), {"c": company, "payload": sent})
  await _run(session, change, c=company, payload=sent)
  return result


# ── Completion ───────────────────────────────────────────────────────


@as_rpc_error
async def complete_sie_import_job(
  session: AsyncSession, company_id: Id, import_id: Id, worker_id: Id, attempt: int, result: Mapping[str, Any], documentation: Mapping[str, Any] | None
) -> None:
  """`complete_sie_import_job`: every chunk is written, so the job is completed, its fiscal year released and its IB named
  as the year's. The manifest keeps the chunks' hashes and the IB's and adjustment's verifikat; the payloads go."""
  job = await lock_sie_execution(session, company_id, import_id, worker_id, attempt)
  unfinished = "SELECT 1 FROM sie_import_chunks WHERE import_id = :i AND phase IN ('vouchers', 'finalize') AND state <> 'completed' LIMIT 1"
  if job["job_phase"] != "finalize" or job["chunks_done"] != job["chunks_total"] or await _row(session, unfinished, i=job["id"]) is not None:
    raise RpcError("SIE import has unfinished work", STALE)
  if result.get("success") is not True or documentation is None or job["file_storage_path"] is None:
    raise RpcError("SIE import archive or result missing", STALE)
  openings = list(
    await session.scalars(
      text("SELECT id FROM journal_entries WHERE import_batch_id = :i AND source_type = 'opening_balance' AND status = 'posted'"), {"i": job["id"]}
    )
  )
  if len(openings) > 1:
    raise RpcError("SIE has multiple opening balance entries")
  opening = openings[0] if openings else None
  if opening is not None:
    named = await _run(
      session,
      """UPDATE fiscal_periods SET opening_balance_entry_id = :e, opening_balances_set = true
          WHERE id = :p AND (opening_balance_entry_id IS NULL OR opening_balance_entry_id = :e)""",
      e=opening,
      p=job["fiscal_period_id"],
    )
    if not named.rowcount:
      raise RpcError("SIE opening balance was changed concurrently")
  await _run(
    session,
    """
    UPDATE sie_imports j SET job_state = 'completed', status = 'completed', opening_balance_entry_id = CAST(:e AS uuid),
        job_result = CAST(:result AS jsonb), migration_documentation = CAST(:documentation AS jsonb), imported_at = clock_timestamp(),
        worker_id = NULL, lease_until = NULL, error_message = NULL,
        manifest = j.manifest || jsonb_build_object(
          'chunks', (SELECT coalesce(jsonb_agg(jsonb_build_object('phase', k.phase, 'number', k.chunk_no, 'hash', k.payload_hash)
                                               ORDER BY k.phase, k.chunk_no), CAST('[]' AS jsonb))
                       FROM sie_import_chunks k WHERE k.import_id = j.id AND k.phase IN ('vouchers', 'finalize')),
          'openingBalanceEntryId', CAST(:e AS uuid),
          'adjustmentEntryId', (SELECT a.id FROM journal_entries a WHERE a.import_batch_id = j.id AND a.source_ordinal =
            CASE WHEN j.manifest #>> '{finalOrdinals,adjustment}' ~ '^[0-9]{1,9}$'
                 THEN (j.manifest #>> '{finalOrdinals,adjustment}')::integer ELSE 50001 END))
     WHERE j.id = :i
    """,
    e=None if opening is None else str(opening),
    result=as_json(result),
    documentation=as_json(documentation),
    i=job["id"],
  )
  await release_year(session, job)
  await _run(
    session,
    """UPDATE sie_import_chunks SET payload = NULL WHERE import_id = :i
          AND (phase IN ('vouchers', 'finalize') OR (phase = 'prepare' AND chunk_no > 100000 AND chunk_no < 200000))""",
    i=job["id"],
  )


# ── The bank sweep after an import ───────────────────────────────────

SIE_BANK_SWEEP_MAX_ATTEMPTS: Final = 5
"""How many claims claim_sie_import_bank_sweep grants one import."""


@as_rpc_error
async def claim_sie_import_bank_sweep(session: AsyncSession, company_id: Id, import_id: Id) -> bool:
  """`claim_sie_import_bank_sweep`: whether this caller may run the matcher for a completed import. A claim older than ten
  minutes is a dead run's (none lasts beyond five) and may be taken over, up to the last attempt."""
  claimed = await _row(
    session,
    """
    UPDATE sie_imports SET bank_sweep = jsonb_build_object('state', 'running', 'started_at', clock_timestamp(),
                                                           'attempt', coalesce((bank_sweep->>'attempt')::integer, 0) + 1)
     WHERE id = :i AND company_id = :c AND job_state = 'completed' AND job_kind = 'import'
       AND (bank_sweep IS NULL OR (bank_sweep->>'state' = 'running'
         AND (bank_sweep->>'started_at')::timestamptz < clock_timestamp() - interval '10 minutes'
         AND coalesce((bank_sweep->>'attempt')::integer, 0) < :attempts))
    RETURNING id
    """,
    i=uid(import_id),
    c=uid(company_id),
    attempts=SIE_BANK_SWEEP_MAX_ATTEMPTS,
  )
  return claimed is not None


@as_rpc_error
async def record_sie_import_bank_sweep(session: AsyncSession, company_id: Id, import_id: Id, summary: Mapping[str, Any]) -> bool:
  """`record_sie_import_bank_sweep`: the finished sweep's receipt, which keeps its claim's attempt. Only a claimed sweep can
  be recorded."""
  if not isinstance(summary, Mapping):
    raise RpcError("record_sie_import_bank_sweep: p_summary must be a JSON object", "22023")
  recorded = await _row(
    session,
    """
    UPDATE sie_imports SET bank_sweep = CAST(:summary AS jsonb)
             || jsonb_build_object('state', 'done', 'attempt', coalesce((bank_sweep->>'attempt')::integer, 1))
     WHERE id = :i AND company_id = :c AND bank_sweep->>'state' = 'running'
    RETURNING id
    """,
    summary=as_json(summary),
    i=uid(import_id),
    c=uid(company_id),
  )
  return recorded is not None
