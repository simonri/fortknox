"""How an SIE import job starts, is replaced, undone and resumed: the database functions start_sie_import_job,
start_sie_append_job, replace_sie_import_job, request_sie_import_undo and resume_sie_import_job, and the refusals they
read (sie_import_admission_refusal, sie_write_lock_refusal, sie_undo_lock_refusal). db_objects: import_export,
python_service, at f55bc8614.

Each runs in the caller's transaction, in a savepoint. A refusal raises RpcError with the SQL's message and SQLSTATE. The
company's advisory lock comes before the year's row, as in api.sie.job_rpc."""

import re
from collections.abc import Mapping
from datetime import date, timedelta
from typing import Any, Final, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.journal_rpc import RpcError, as_rpc_error
from api.reconciliation.service import reconcile_sie_import
from api.sie.job_rpc import CHANGED, COMPANY_LOCK, INVALID, STALE, Id, Job, as_json, authorize, job_actor, uid

_NOT_FOUND: Final = "P0002"
_DENIED: Final = "42501"
_SHA256: Final = re.compile(r"[0-9a-f]{64}")
_MANIFEST_BYTES: Final = 1_000_000

_ACTOR_TYPES: Final = frozenset({"user", "api_key", "mcp_oauth", "cron", "system", "agent_chat", "service_account"})
"""sie_imports.undo_actor_type's CHECK values."""


async def _row(session: AsyncSession, statement: str, **params: Any) -> dict[str, Any] | None:
  row = (await session.execute(text(statement), params)).mappings().first()
  return None if row is None else dict(row)


async def _lock_company(session: AsyncSession, company_id: UUID) -> None:
  await session.execute(text(f"SELECT pg_advisory_xact_lock({COMPANY_LOCK})"), {"c": company_id})


async def _locked_period(session: AsyncSession, company_id: UUID, period_id: Id | None) -> dict[str, Any] | None:
  if period_id is None:
    return None
  return await _row(session, "SELECT * FROM fiscal_periods WHERE id = :p AND company_id = :c FOR UPDATE", p=uid(period_id), c=company_id)


async def _is_administrator(session: AsyncSession, company_id: UUID, actor: UUID) -> bool:
  member = "SELECT 1 FROM company_members WHERE company_id = :c AND user_id = :a AND role IN ('owner', 'admin')"
  return await _row(session, member, c=company_id, a=actor) is not None


# ── What stands in the way ───────────────────────────────────────────


async def sie_import_prior_activity(session: AsyncSession, company_id: Id, period_end: date, supersedes_import_id: Id | None) -> bool:
  """`sie_import_prior_activity`: the books hold a verifikat other than an IB or a storno up to the year's end, that the
  import to replace did not write. The file's IB is then not booked: the year continues earlier bookkeeping."""
  found = await _row(
    session,
    """SELECT 1 FROM journal_entries WHERE company_id = :c AND source_type NOT IN ('opening_balance', 'storno') AND status = 'posted'
         AND (CAST(:s AS uuid) IS NULL OR import_batch_id IS DISTINCT FROM CAST(:s AS uuid)) AND entry_date <= :end LIMIT 1""",
    c=uid(company_id),
    s=None if supersedes_import_id is None else str(supersedes_import_id),
    end=period_end,
  )
  return found is not None


async def sie_import_admission_refusal(
  session: AsyncSession,
  company_id: Id,
  period_id: Id | None,
  period_start: date,
  period_end: date,
  supersedes_import_id: Id | None,
  import_opening_balances: bool | None,
) -> dict[str, Any] | None:
  """`sie_import_admission_refusal` (crm#1272): why the year admits no import, or None. The one rule the start and the
  preflight read. `{reason: 'unfinished_import' | 'existing_import', import_id}`, or `{reason: 'opening_balance', entry_id,
  voucher, entry_date, message}` for an IB no import owns when the file's own would be booked on top of it."""
  company = uid(company_id)
  period = None if period_id is None else await _row(session, "SELECT * FROM fiscal_periods WHERE id = :p AND company_id = :c", p=uid(period_id), c=company)
  start, end = (period["period_start"], period["period_end"]) if period else (period_start, period_end)
  given = {"c": company, "s": None if supersedes_import_id is None else str(supersedes_import_id)}

  unfinished = await _row(
    session,
    """SELECT id FROM sie_imports WHERE company_id = :c AND job_state NOT IN ('completed', 'undone', 'failed')
         AND id IS DISTINCT FROM CAST(:s AS uuid) ORDER BY created_at DESC LIMIT 1""",
    **given,
  )
  hold = period["import_hold"] if period else None
  blocking = unfinished["id"] if unfinished else hold if hold is not None and str(hold) != given["s"] else None
  if blocking is not None:
    return {"reason": "unfinished_import", "import_id": str(blocking)}

  existing = await _row(
    session,
    """SELECT import_batch_id AS id FROM journal_entries WHERE company_id = :c AND fiscal_period_id = CAST(:p AS uuid) AND status = 'posted'
         AND (source_type = 'import' OR (source_type = 'opening_balance' AND import_batch_id IS NOT NULL))
         AND (CAST(:s AS uuid) IS NULL OR import_batch_id IS DISTINCT FROM CAST(:s AS uuid)) LIMIT 1""",
    p=None if period_id is None else str(period_id),
    **given,
  ) or await _row(
    session,
    """SELECT id FROM sie_imports WHERE company_id = :c AND fiscal_year_start <= :end AND fiscal_year_end >= :start
         AND id IS DISTINCT FROM CAST(:s AS uuid) AND (status = 'completed' OR (job_state IS NULL AND status IN ('pending', 'mapped')))
         ORDER BY created_at DESC LIMIT 1""",
    start=start,
    end=end,
    **given,
  )
  if existing is not None:
    return {"reason": "existing_import", "import_id": None if existing["id"] is None else str(existing["id"])}

  if not import_opening_balances or await sie_import_prior_activity(session, company, end, supersedes_import_id):
    return None
  opening = await _row(
    session,
    """SELECT id, voucher_series, voucher_number, entry_date FROM journal_entries WHERE company_id = :c AND fiscal_period_id = CAST(:p AS uuid)
         AND status = 'posted' AND source_type = 'opening_balance' AND import_batch_id IS NULL ORDER BY entry_date, voucher_number LIMIT 1""",
    c=company,
    p=None if period_id is None else str(period_id),
  )
  if opening is None:
    return None
  number = opening["voucher_number"]
  voucher = f"{opening['voucher_series'] or ''}{'' if number is None else number}"
  return {
    "reason": "opening_balance",
    "entry_id": str(opening["id"]),
    "voucher": voucher,
    "entry_date": opening["entry_date"].isoformat(),
    "message": f"Räkenskapsåret {start} till {end} har redan en bokförd ingående balans (verifikation {voucher}, {opening['entry_date']}), "
    + "och importen skulle bokföra filens ingående balans en gång till. Importera filen utan ingående balanser, "
    + "så läggs verifikationerna ovanpå den bokförda. Är det filens ingående balans som stämmer, korrigera den "
    + "bokförda först och importera sedan utan ingående balanser.",
  }


async def sie_write_lock_refusal(
  session: AsyncSession, company_id: Id, period_id: Id | None, first: date | None, last: date | None, action: Literal["undo", "replace"]
) -> str | None:
  """`sie_write_lock_refusal` (crm#1022): the sentence for a closed or locked year, or a lock date on or after `first`, the
  first day the undo or the replacement writes on; None when nothing is locked."""
  company = uid(company_id)
  period = None if period_id is None else await _row(session, "SELECT * FROM fiscal_periods WHERE id = :p AND company_id = :c", p=uid(period_id), c=company)
  undoing = action == "undo"
  if period is not None:
    label = f"Räkenskapsåret {period['name']} ({period['period_start']} till {period['period_end']})"
    if period["is_closed"]:
      if period["closed_externally"] and period["closing_entry_id"] is None:
        return (
          f"{label} är markerat som avslutat i ett tidigare program. Öppna det igen under "
          + "Inställningar > Bokföring > Räkenskapsår (knappen Öppna igen) först och försök igen."
        )
      return f"{label} är stängt och tar inte emot fler verifikationer, så importen kan inte {'ångras.' if undoing else 'ersättas.'}"
    if period["locked_at"] is not None:
      return f"{label} är låst. Lås upp det under Inställningar > Bokföring > Räkenskapsår först och försök igen."
  if first is None:
    return None
  settings = await _row(session, "SELECT bookkeeping_locked_through AS day FROM company_settings WHERE company_id = :c", c=company)
  locked = settings["day"] if settings else None
  if locked is None or locked < first:
    return None
  dates = f"{first} till {last}" if last is not None and last > first else f"{first}"
  writes = (
    "ångringen bokför storno med de importerade verifikationernas datum,"
    if undoing
    else "ersättningen bokför storno och de nya verifikationerna i räkenskapsåret,"
  )
  return (
    f"Bokföringen är låst t.o.m. {locked}, och {writes} {dates}. Lås upp till och med {first} först: sätt "
    + f"Bokföring låst t.o.m. till {first - timedelta(days=1)} eller tidigare, eller töm fältet, under Inställningar > Bokföring och "
    + f"försök igen. Lås bokföringen igen när {'ångringen' if undoing else 'den nya importen'} är klar."
  )


async def sie_undo_lock_refusal(session: AsyncSession, company_id: Id, import_id: Id) -> str | None:
  """`sie_undo_lock_refusal`: sie_write_lock_refusal for the days the import's posted verifikat, and so their stornos, are
  dated on."""
  written = await _row(
    session,
    """SELECT i.fiscal_period_id AS period, min(j.entry_date) AS first, max(j.entry_date) AS last FROM sie_imports i
         LEFT JOIN journal_entries j ON j.company_id = i.company_id AND j.import_batch_id = i.id AND j.status = 'posted'
        WHERE i.id = :i AND i.company_id = :c GROUP BY i.fiscal_period_id""",
    i=uid(import_id),
    c=uid(company_id),
  )
  return None if written is None else await sie_write_lock_refusal(session, company_id, written["period"], written["first"], written["last"], "undo")


async def _refuse_locked_undo(session: AsyncSession, company_id: UUID, import_id: UUID) -> None:
  refusal = await sie_undo_lock_refusal(session, company_id, import_id)
  if refusal is not None:
    raise RpcError(f"SIE_IMPORT_PERIOD_LOCKED: {refusal}", STALE)


# ── Start ────────────────────────────────────────────────────────────


def _source_manifest(manifest: Mapping[str, Any], **kept: Any) -> dict[str, Any]:
  """What a start takes from its caller: the source inputs, never checkpoints, which are the worker's. `commit_actor`, who
  submitted the import, is a key only when there is one."""
  actor = manifest.get("commit_actor")
  source = {key: manifest.get(key) for key in ("input", "file_storage_path", "originalSource")}
  return {**source, **kept, **({"commit_actor": actor} if isinstance(actor, dict) else {})}


async def _check_manifest(session: AsyncSession, file_hash: str | None, manifest: Any) -> None:
  if isinstance(manifest, dict) and file_hash is not None and _SHA256.fullmatch(file_hash):
    size = await _row(session, "SELECT octet_length(CAST(CAST(:m AS jsonb) AS text)) AS bytes", m=as_json(manifest))
    if size is not None and size["bytes"] <= _MANIFEST_BYTES:
      return
  raise RpcError("Invalid SIE import manifest", INVALID)


async def _open_period(session: AsyncSession, company_id: UUID, period_id: Id, manifest: str) -> dict[str, Any]:
  """The year, locked, when it is open and the file's year fits in it."""
  period = await _locked_period(session, company_id, period_id)
  if period is None:
    raise RpcError("Fiscal period not found", _NOT_FOUND)
  fits = await _row(
    session,
    """SELECT 1 FROM (SELECT CAST(CAST(:m AS jsonb) #>> '{input,fiscalYear,start}' AS date) AS first,
                             CAST(CAST(:m AS jsonb) #>> '{input,fiscalYear,end}' AS date) AS last) source
        WHERE source.first >= :start AND source.last <= :end AND source.first <= source.last""",
    m=manifest,
    start=period["period_start"],
    end=period["period_end"],
  )
  if fits is None:
    raise RpcError("SIE source fiscal year does not fit the target period", INVALID)
  if period["is_closed"] or period["locked_at"] is not None:
    raise RpcError("Fiscal period is locked or closed", STALE)
  return period


async def _live_job(session: AsyncSession, company_id: UUID, period_id: Id, file_hash: str, manifest: str, but: Id | None = None) -> Job | None:
  """The newest job of this very file in the year; `same_input` says whether it was started with this input."""
  return await _row(
    session,
    """SELECT *, manifest->'input' IS NOT DISTINCT FROM CAST(:m AS jsonb)->'input' AS same_input FROM sie_imports
        WHERE company_id = :c AND fiscal_period_id = :p AND file_hash = :h AND job_state IS NOT NULL AND job_state NOT IN ('undone', 'failed')
          AND id IS DISTINCT FROM CAST(:but AS uuid) ORDER BY created_at DESC LIMIT 1""",
    c=company_id,
    p=uid(period_id),
    h=file_hash,
    m=manifest,
    but=None if but is None else str(but),
  )


async def _insert_job(
  session: AsyncSession,
  company_id: UUID,
  actor: UUID,
  period: Mapping[str, Any],
  filename: str,
  file_hash: str,
  manifest: dict[str, Any],
  *,
  supersedes_import_id: Id | None = None,
  base_import_id: Id | None = None,
) -> Job:
  """The queued job, holding its year unless another import does: a replaced one keeps the hold until its last undo step."""
  job = await _row(
    session,
    """INSERT INTO sie_imports (company_id, user_id, filename, file_hash, sie_type, fiscal_period_id, fiscal_year_start, fiscal_year_end,
         status, job_state, job_phase, manifest, supersedes_import_id, base_import_id, file_storage_path, execution_actor_id)
       VALUES (:c, :a, :name, :h, 4, :p, :start, :end, 'pending', 'queued', 'prepare', CAST(:m AS jsonb), CAST(:supersedes AS uuid),
         CAST(:base AS uuid), CAST(:m AS jsonb)->>'file_storage_path', :a) RETURNING *""",
    c=company_id,
    a=actor,
    name=filename,
    h=file_hash,
    p=period["id"],
    start=period["period_start"],
    end=period["period_end"],
    m=as_json(manifest),
    supersedes=None if supersedes_import_id is None else str(supersedes_import_id),
    base=None if base_import_id is None else str(base_import_id),
  )
  assert job is not None
  await session.execute(text("UPDATE fiscal_periods SET import_hold = :i WHERE id = :p AND import_hold IS NULL"), {"i": job["id"], "p": period["id"]})
  return job


def _without_verdict(job: Job) -> Job:
  return {key: value for key, value in job.items() if key != "same_input"}


@as_rpc_error
async def start_sie_import_job(
  session: AsyncSession,
  company_id: Id,
  actor: Id,
  period_id: Id,
  filename: str,
  file_hash: str,
  manifest: dict[str, Any],
  supersedes_import_id: Id | None = None,
) -> Job:
  """`start_sie_import_job`: the queued job, or the one an identical request already started."""
  company, submitter = uid(company_id), uid(actor)
  await authorize(session, company, submitter)
  await _check_manifest(session, file_hash, manifest)
  source = _source_manifest(manifest)
  sent = as_json(source)
  await _lock_company(session, company)
  period = await _open_period(session, company, period_id, sent)
  job = await _live_job(session, company, period_id, file_hash, sent, but=supersedes_import_id)
  if job is not None:
    if not job["same_input"]:
      raise RpcError("SIE retry has different mapping or options", CHANGED)
    return _without_verdict(job)
  # The job books the file's IB only when importOpeningBalances is true (api.sie.job_preparation).
  options = (source["input"] or {}).get("options") or {}
  opens = options.get("importOpeningBalances") is True
  refusal = await sie_import_admission_refusal(session, company, period_id, period["period_start"], period["period_end"], supersedes_import_id, opens)
  if refusal is not None:
    raise RpcError(
      {
        "unfinished_import": "SIE import is unfinished: resume or undo it",
        "existing_import": "Existing SIE import requires reviewed replacement or reconciliation",
        "opening_balance": f"SIE_IMPORT_PERIOD_HAS_OPENING_BALANCE: {refusal.get('message')}",
      }[refusal["reason"]],
      STALE,
    )
  if supersedes_import_id is not None:
    undone = "SELECT 1 FROM sie_imports WHERE id = :s AND company_id = :c AND fiscal_period_id = :p AND job_state IN ('undone', 'undoing')"
    if await _row(session, undone, s=uid(supersedes_import_id), c=company, p=uid(period_id)) is None:
      raise RpcError("SIE predecessor has not been completely undone", STALE)
  prior_activity = await sie_import_prior_activity(session, company, period["period_end"], supersedes_import_id)
  return await _insert_job(
    session,
    company,
    submitter,
    period,
    filename,
    file_hash,
    {**source, "prior_activity": prior_activity},
    supersedes_import_id=supersedes_import_id,
  )


@as_rpc_error
async def start_sie_append_job(
  session: AsyncSession, company_id: Id, actor: Id, period_id: Id, filename: str, file_hash: str, manifest: dict[str, Any], base_import_id: Id | None
) -> Job:
  """`start_sie_append_job` (issue #108): a job adding to the year's completed import, or the one an identical request
  already started."""
  company, submitter = uid(company_id), uid(actor)
  await authorize(session, company, submitter)
  await _check_manifest(session, None if base_import_id is None else file_hash, manifest)
  if ((manifest.get("input") or {}).get("options") or {}).get("onExistingPeriod") != "append":
    raise RpcError("Invalid SIE import manifest", INVALID)
  assert base_import_id is not None
  program = manifest.get("source_program")
  source = _source_manifest(manifest, source_program=program if isinstance(program, str) else None)
  sent = as_json(source)
  await _lock_company(session, company)
  period = await _open_period(session, company, period_id, sent)
  job = await _live_job(session, company, period_id, file_hash, sent)
  if job is not None:
    if job["base_import_id"] != uid(base_import_id) or not job["same_input"]:
      raise RpcError("SIE retry has different mapping or options", CHANGED)
    return _without_verdict(job)
  unfinished = "SELECT 1 FROM sie_imports WHERE company_id = :c AND job_state NOT IN ('completed', 'undone', 'failed') LIMIT 1"
  if period["import_hold"] is not None or await _row(session, unfinished, c=company) is not None:
    raise RpcError("SIE import is unfinished: resume or undo it", STALE)
  base = """SELECT 1 FROM sie_imports WHERE id = :b AND company_id = :c AND fiscal_period_id = :p AND job_kind = 'import'
              AND job_state = 'completed' AND base_import_id IS NULL"""
  if await _row(session, base, b=uid(base_import_id), c=company, p=uid(period_id)) is None:
    raise RpcError("SIE append requires a completed base import of the year", STALE)
  return await _insert_job(session, company, submitter, period, filename, file_hash, {**source, "prior_activity": True}, base_import_id=base_import_id)


@as_rpc_error
async def replace_sie_import_job(
  session: AsyncSession, company_id: Id, actor: Id, period_id: Id, filename: str, file_hash: str, manifest: dict[str, Any], supersedes_import_id: Id
) -> Job:
  """`replace_sie_import_job`: Ersätt import. The import to replace is undone and the new job waits behind it."""
  company = uid(company_id)
  await authorize(session, company, actor)
  await _lock_company(session, company)
  previous = await _row(
    session,
    "SELECT * FROM sie_imports WHERE id = :s AND company_id = :c AND fiscal_period_id = :p FOR UPDATE",
    s=uid(supersedes_import_id),
    c=company,
    p=uid(period_id),
  )
  if previous is None or previous["job_state"] is None or previous["job_kind"] != "import":
    raise RpcError("Legacy SIE import requires reviewed reconciliation before replacement", STALE)
  job = await _row(
    session,
    """SELECT *, file_hash = :h AND manifest->'input' IS NOT DISTINCT FROM CAST(:m AS jsonb)->'input' AS same_input FROM sie_imports
        WHERE supersedes_import_id = :s AND company_id = :c AND job_state NOT IN ('undone', 'failed') ORDER BY created_at DESC LIMIT 1""",
    s=previous["id"],
    c=company,
    h=file_hash,
    m=as_json(manifest),
  )
  if job is not None:
    if not job["same_input"]:
      raise RpcError("SIE replacement already reserved with different input", CHANGED)
    return _without_verdict(job)
  if previous["job_state"] not in ("completed", "undoing", "undone"):
    raise RpcError("SIE import is unfinished: resume or undo it first", STALE)
  period = await _locked_period(session, company, period_id)
  if period is not None:
    refusal = await sie_write_lock_refusal(session, company, period_id, period["period_start"], period["period_end"], "replace")
    if refusal is not None:
      raise RpcError(f"SIE_IMPORT_PERIOD_LOCKED: {refusal}", STALE)
  if previous["job_state"] == "completed":
    # The undo is made on behalf of whoever submits the replacement.
    sealed = manifest.get("commit_actor")
    actor_type = sealed.get("type") if isinstance(sealed, dict) else None
    label = sealed.get("label") if isinstance(sealed, dict) and actor_type in _ACTOR_TYPES else None
    await request_sie_import_undo(session, company, previous["id"], actor, actor_type if actor_type in _ACTOR_TYPES else None, label and str(label)[:200])
  return await start_sie_import_job(session, company, actor, period_id, filename, file_hash, manifest, supersedes_import_id)


# ── Undo and resume ──────────────────────────────────────────────────


async def _locked_job(session: AsyncSession, company_id: UUID, import_id: UUID) -> Job:
  job = await _row(session, "SELECT * FROM sie_imports WHERE id = :i AND company_id = :c FOR UPDATE", i=import_id, c=company_id)
  if job is None or job["job_state"] is None:
    raise RpcError("SIE execution not found", _NOT_FOUND)
  return job


_LIVE_APPEND: Final = "SELECT 1 FROM sie_imports WHERE company_id = :c AND base_import_id = :i AND job_state NOT IN ('undone', 'failed') LIMIT 1"
# Three-valued as the SQL was: once the undo runs, a job that supersedes nothing gives NULL and is not in the way either.
_OTHER_JOB: Final = """
  SELECT 1 FROM sie_imports other WHERE other.company_id = :c AND other.id <> :i AND other.job_state NOT IN ('completed', 'undone', 'failed')
    AND NOT (CAST(:undoing AS boolean) AND other.supersedes_import_id = :i) LIMIT 1
"""
_LIVE_REVERSAL: Final = """
  SELECT 1 FROM journal_entries original JOIN journal_entries reversal ON reversal.reverses_id = original.id AND reversal.company_id = :c
   WHERE original.company_id = :c AND original.import_batch_id = :i AND original.status = 'posted' AND reversal.status IN ('draft', 'posted') LIMIT 1
"""
_LIVE_CORRECTION: Final = """
  WITH RECURSIVE descendants AS (
    SELECT id FROM journal_entries WHERE company_id = :c AND import_batch_id = :i
    UNION SELECT j.id FROM journal_entries j JOIN descendants d ON j.correction_of_id = d.id WHERE j.company_id = :c
  ) SELECT 1 FROM descendants d JOIN journal_entries j ON j.id = d.id
     WHERE j.status IN ('draft', 'posted') AND j.import_batch_id IS DISTINCT FROM :i LIMIT 1
"""


@as_rpc_error
async def request_sie_import_undo(
  session: AsyncSession, company_id: Id, import_id: Id, actor: Id, actor_type: str | None = None, actor_label: str | None = None
) -> Job:
  """`request_sie_import_undo`: Ångra import. The job goes to its undo phase, holding its year, or is refused before
  anything is queued. `actor_type` and `actor_label` are who asked, which every storno records."""
  await authorize(session, company_id, actor)
  company, job_id, asker = uid(company_id), uid(import_id), uid(actor)
  if not await _is_administrator(session, company, asker):
    raise RpcError("SIE reversal requires company owner or administrator", _DENIED)
  await _lock_company(session, company)
  job = await _locked_job(session, company, job_id)
  if job["job_kind"] != "import":
    raise RpcError("Reviewed repair requires its reviewed stop action", STALE)
  if job["job_state"] in ("undone", "failed"):
    return job
  given = {"c": company, "i": job_id}
  if await _row(session, _LIVE_APPEND, **given) is not None:
    raise RpcError("SIE undo requires review: an append batch is live", STALE)
  if await _row(session, _OTHER_JOB, undoing=job["job_phase"] == "undo", **given) is not None:
    raise RpcError("Another SIE execution must finish before undo", STALE)
  # A lock date takes the same row locks before it moves (guard_sie_company_lock_date), so the lock refusal below holds
  # until the hold is committed.
  period = await _locked_period(session, company, job["fiscal_period_id"])
  if await _row(session, _LIVE_REVERSAL, **given) is not None:
    raise RpcError("SIE undo requires review: a voucher reversal is already in progress", STALE)
  if await _row(session, _LIVE_CORRECTION, **given) is not None:
    raise RpcError("SIE undo requires review: an imported voucher has a live correction", STALE)
  await _refuse_locked_undo(session, company, job_id)
  if period is not None:
    if period["import_hold"] not in (None, job_id):
      raise RpcError("SIE period is locked or has another execution", STALE)
    await session.execute(text("UPDATE fiscal_periods SET import_hold = :i WHERE id = :p"), {"i": job_id, "p": period["id"]})
  undoing = await _row(
    session,
    """UPDATE sie_imports SET job_state = 'undoing', job_phase = 'undo', job_attempt = job_attempt + 1, execution_actor_id = :a,
         worker_id = NULL, lease_until = NULL, next_attempt_at = NULL, error_message = NULL, undo_actor_type = :type, undo_actor_label = :label
        WHERE id = :i RETURNING *""",
    a=asker,
    type=actor_type,
    label=None if actor_type is None else actor_label,
    i=job_id,
  )
  assert undoing is not None
  return undoing


@as_rpc_error
async def resume_sie_import_job(session: AsyncSession, company_id: Id, import_id: Id, actor: Id) -> Job:
  """`resume_sie_import_job`: Fortsätt. The wait before the next attempt is cleared and the job goes on from its committed
  progress; a finished job is answered as it is."""
  await authorize(session, company_id, actor)
  company, job_id, asker = uid(company_id), uid(import_id), uid(actor)
  await _lock_company(session, company)
  job = await _locked_job(session, company, job_id)
  if job["job_state"] in ("completed", "undone", "failed"):
    return job
  if asker != job_actor(job) and not await _is_administrator(session, company, asker):
    raise RpcError("SIE recovery requires company administrator", _DENIED)
  if job["job_kind"] == "import" and job["job_phase"] == "undo":
    await _refuse_locked_undo(session, company, job_id)
  await session.execute(text("UPDATE sie_imports SET execution_actor_id = :a, next_attempt_at = NULL WHERE id = :i"), {"a": asker, "i": job_id})
  return await reconcile_sie_import(session, company, job_id, asker)
