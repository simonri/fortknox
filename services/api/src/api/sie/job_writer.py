"""The ledger writes of the SIE import job as the database functions of the same names made them (db_objects:
import_export, python_service): import_sie_chunk with its writer write_sie_job_entries (their latest body migration
20261118130000), undo_sie_import_chunk, and undo_sie_duplicate_repair_chunk with the hash and links it reviews a
verifikat by. Only api.bookkeeping.engine calls the chunk functions (PLAN 4.3).

A chunk is one transaction of the worker's, under the job's lease (api.sie.job_rpc.lock_sie_execution): its verifikat,
their numbers and its receipt commit together or not at all. The entries stay the stored JSON and are read by SQL, so
the hashes over them are the ones Accounted's database made."""

import json
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any, Final, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.journal_rpc import RpcError, as_rpc_error
from api.common.db import current_db_context, sanctioned
from api.common.db.statement_timeout import apply_rpc_statement_timeout, function_statement_timeout
from api.sie.job_rpc import CHANGED, INVALID, STALE, Id, Job, as_json, job_actor, lock_sie_execution, release_year, uid

_ACTOR_TYPES: Final = ("user", "api_key", "mcp_oauth", "cron", "system", "agent_chat", "service_account")
_REPAIR_ACTOR: Final = ("system", "SIE duplicate repair")

WRITER_TIMEOUT: Final = "30s"
"""What the functions gave each of their statements, below the HTTP gateway's limit."""

type Actor = tuple[str | None, str | None]


async def _run(session: AsyncSession, statement: str, **params: Any) -> Any:
  return await session.execute(text(statement), params)


async def _first(session: AsyncSession, statement: str, **params: Any) -> Any:
  return (await _run(session, statement, **params)).first()


@asynccontextmanager
async def _committing_as(session: AsyncSession, actor: Actor) -> AsyncIterator[None]:
  """The actor the chunk's verifikat and audit rows record: who submitted the import or asked for its undo, not the worker
  running it. None records no one. A refusal takes the setting with its savepoint."""
  set_actor = "SELECT set_config('app.actor_type', :t, true), set_config('app.actor_label', :l, true)"
  await _run(session, set_actor, t=actor[0] or "", l=(actor[1] or "") if actor[0] else "")
  yield
  ctx = current_db_context(session)
  await _run(session, set_actor, t=(ctx.actor_type if ctx else None) or "", l=(ctx.actor_label if ctx else None) or "")


async def _take_writer_slot(session: AsyncSession) -> None:
  """At most two chunks are written at a time on the platform. A lease can lapse during a slow transaction; the slot is held
  until it ends."""
  for slot in range(2):
    if await session.scalar(text("SELECT pg_try_advisory_xact_lock(hashtextextended(:slot, 0))"), {"slot": f"sie-writer-slot:{slot}"}):
      return
  raise RpcError("SIE platform write capacity is busy", "55P03")


# ── Writing ──────────────────────────────────────────────────────────


def _snapshots(entry: str, rows: str) -> str:
  """sie_correction_snapshots: a voucher's #BTRANS or #RTRANS rows in the shape correct_entry_lines_inline logs."""
  return f"""(
        SELECT coalesce(jsonb_agg(jsonb_build_object(
                 'id', gen_random_uuid(),
                 'journal_entry_id', {entry},
                 'account_number', btrim(r.value->>'account_number'),
                 'debit_amount', round(coalesce((r.value->>'debit_amount')::numeric, 0), 2),
                 'credit_amount', round(coalesce((r.value->>'credit_amount')::numeric, 0), 2),
                 'currency', 'SEK',
                 'line_description', nullif(btrim(coalesce(r.value->>'line_description', '')), ''),
                 'sort_order', coalesce((r.value->>'sort_order')::integer, r.ord::integer - 1),
                 'signature', nullif(btrim(coalesce(r.value->>'signature', '')), '')) ORDER BY r.ord), CAST('[]' AS jsonb))
          FROM jsonb_array_elements({rows}) WITH ORDINALITY AS r(value, ord) WHERE jsonb_typeof(r.value) = 'object')"""


# One statement: numbers per series, draft headers, their lines, the source system's correction history and the numbers a
# gap holds. A header is matched to its entry by (series, voucher_number), unique here since each series gets a
# contiguous block. The history is logged, never booked: the ledger is the file's #TRANS rows only.
_WRITE_ENTRIES: Final = f"""
  WITH src AS (
    SELECT
      e.ord,
      e.value AS entry,
      COALESCE(NULLIF(e.value->>'series', ''), 'A') AS series,
      COALESCE((e.value->'numberGap'->>'count')::integer, 0) AS gap
    FROM jsonb_array_elements(CAST(:entries AS jsonb)) WITH ORDINALITY AS e(value, ord)
  ),
  counts AS (
    SELECT series, sum(1 + gap)::integer AS cnt, min(ord) AS first_ord
    FROM src
    GROUP BY series
  ),
  reserved AS (
    INSERT INTO voucher_sequences
      (company_id, user_id, fiscal_period_id, voucher_series, last_number)
    SELECT :c, :u, :p, c.series, c.cnt
    FROM counts c
    ORDER BY c.first_ord
    ON CONFLICT (company_id, fiscal_period_id, voucher_series)
    DO UPDATE SET
      last_number = voucher_sequences.last_number + EXCLUDED.last_number,
      updated_at = now()
    RETURNING voucher_series, last_number
  ),
  numbered AS (
    SELECT
      s.ord,
      s.entry,
      s.series,
      s.gap,
      (r.last_number - c.cnt
        + sum(1 + s.gap) OVER (PARTITION BY s.series ORDER BY s.ord
            ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW))::integer AS voucher_number
    FROM src s
    JOIN counts c ON c.series = s.series
    JOIN reserved r ON r.voucher_series = s.series
  ),
  headers AS (
    INSERT INTO journal_entries (
      user_id,
      company_id,
      fiscal_period_id,
      voucher_number,
      voucher_series,
      entry_date,
      description,
      source_type,
      source_voucher_series,
      source_voucher_number,
      status,
      committed_at, import_batch_id, source_ordinal, source_content_hash
    )
    SELECT
      :u,
      :c,
      :p,
      n.voucher_number,
      n.series,
      (n.entry->>'date')::date,
      n.entry->>'description',
      COALESCE(NULLIF(n.entry->>'sourceType', ''), 'import'),
      NULLIF(n.entry->>'sourceSeries', ''),
      CASE
        WHEN n.entry ? 'sourceNumber' AND n.entry->>'sourceNumber' IS NOT NULL
        THEN (n.entry->>'sourceNumber')::integer
        ELSE NULL
      END,
      'draft',
      NULL, (n.entry->>'sieImportId')::uuid, (n.entry->>'sourceOrdinal')::integer,
      encode(extensions.digest((n.entry - 'sieImportId' - 'sourceOrdinal' - 'numberGap')::text, 'sha256'), 'hex')
    FROM numbered n
    ORDER BY n.ord
    RETURNING id, voucher_series, voucher_number
  ),
  placed AS (
    SELECT n.ord, n.entry, n.series, n.voucher_number, h.id
    FROM numbered n
    JOIN headers h
      ON h.voucher_series = n.series
     AND h.voucher_number = n.voucher_number
  ),
  lines AS (
    INSERT INTO journal_entry_lines (
      journal_entry_id,
      account_number,
      account_id,
      debit_amount,
      credit_amount,
      currency,
      line_description,
      sort_order,
      dimensions
    )
    SELECT
      p.id,
      l.value->>'account_number',
      CASE
        WHEN l.value ? 'account_id' AND l.value->>'account_id' IS NOT NULL
        THEN (l.value->>'account_id')::uuid
        ELSE NULL
      END,
      COALESCE((l.value->>'debit_amount')::numeric, 0),
      COALESCE((l.value->>'credit_amount')::numeric, 0),
      COALESCE(NULLIF(l.value->>'currency', ''), 'SEK'),
      NULLIF(l.value->>'line_description', ''),
      COALESCE((l.value->>'sort_order')::integer, 0),
      COALESCE(l.value->'dimensions', CAST('{{}}' AS jsonb))
    FROM placed p
    CROSS JOIN LATERAL jsonb_array_elements(p.entry->'lines') WITH ORDINALITY AS l(value, ord)
    ORDER BY p.ord, l.ord
    RETURNING journal_entry_id
  ),
  corrected AS (
    SELECT
      p.id,
      p.entry,
      CASE WHEN jsonb_typeof(p.entry->'corrections'->'struck') = 'array'
           THEN p.entry->'corrections'->'struck' ELSE CAST('[]' AS jsonb) END AS struck,
      CASE WHEN jsonb_typeof(p.entry->'corrections'->'added') = 'array'
           THEN p.entry->'corrections'->'added' ELSE CAST('[]' AS jsonb) END AS added
    FROM placed p
    WHERE jsonb_typeof(p.entry->'corrections') = 'object'
  ),
  history AS (
    INSERT INTO journal_entry_rattelse_log (
      company_id,
      journal_entry_id,
      rattelse_type,
      struck_lines,
      added_lines,
      actor,
      source,
      sie_import_id,
      external_signature
    )
    SELECT
      :c,
      c.id,
      'lines',
      {_snapshots('c.id', 'c.struck')},
      {_snapshots('c.id', 'c.added')},
      NULL,
      'sie_import',
      NULLIF(btrim(COALESCE(c.entry->>'sieImportId', '')), '')::uuid,
      NULLIF(btrim(COALESCE(c.entry->'corrections'->>'signature', '')), '')
    FROM corrected c
    WHERE jsonb_array_length(c.struck) > 0 OR jsonb_array_length(c.added) > 0
    RETURNING journal_entry_id
  ),
  held_numbers AS (
    INSERT INTO voucher_gap_explanations
      (company_id, user_id, fiscal_period_id, voucher_series, gap_start, gap_end, explanation)
    SELECT :c, :u, :p, n.series,
      n.voucher_number - n.gap, n.voucher_number - 1,
      left(btrim(n.entry->'numberGap'->>'explanation'), 500)
    FROM numbered n
    WHERE n.gap > 0
    ON CONFLICT (company_id, fiscal_period_id, voucher_series, gap_start, gap_end) DO NOTHING
    RETURNING id
  )
  SELECT jsonb_agg(
    jsonb_build_object(
      'id', p.id,
      'sourceId', p.entry->>'sourceId',
      'sourceOrdinal', (p.entry->>'sourceOrdinal')::integer,
      'series', p.series,
      'voucherNumber', p.voucher_number,
      'sourceType', COALESCE(NULLIF(p.entry->>'sourceType', ''), 'import')
    )
    ORDER BY p.ord
  )
  FROM placed p
"""

_ENTRIES: Final = "jsonb_array_elements(CAST(:entries AS jsonb)) WITH ORDINALITY AS e(value, ord)"

_OUTSIDE_YEAR: Final = f"""
  SELECT e.value->>'sourceId' FROM {_ENTRIES} JOIN fiscal_periods p ON p.id = :p AND p.company_id = :c
   WHERE e.value->>'date' IS NULL OR (e.value->>'date')::date NOT BETWEEN p.period_start AND p.period_end LIMIT 1
"""
_WITHOUT_LINES: Final = f"""
  SELECT e.value->>'sourceId' FROM {_ENTRIES}
   WHERE jsonb_typeof(e.value->'lines') IS DISTINCT FROM 'array' OR jsonb_array_length(e.value->'lines') = 0 ORDER BY e.ord LIMIT 1
"""
_INVALID_GAP: Final = f"""
  SELECT e.value->>'sourceId' FROM {_ENTRIES}
   WHERE e.value ? 'numberGap'
     AND (jsonb_typeof(e.value->'numberGap') IS DISTINCT FROM 'object'
       OR coalesce(e.value->'numberGap'->>'count', '') !~ '^[1-9][0-9]{{0,4}}$'
       OR btrim(coalesce(e.value->'numberGap'->>'explanation', '')) = '')
   ORDER BY e.ord LIMIT 1
"""
# The import a correction history names becomes part of the audit trail, so it must be the company's own.
_FOREIGN_IMPORT: Final = f"""
  SELECT h.sie_import_id FROM (
    SELECT nullif(btrim(coalesce(e.value->>'sieImportId', '')), '')::uuid AS sie_import_id FROM {_ENTRIES}
     WHERE jsonb_typeof(e.value->'corrections') = 'object'
       AND ((jsonb_typeof(e.value->'corrections'->'struck') = 'array' AND jsonb_array_length(e.value->'corrections'->'struck') > 0)
         OR (jsonb_typeof(e.value->'corrections'->'added') = 'array' AND jsonb_array_length(e.value->'corrections'->'added') > 0))) h
   WHERE h.sie_import_id IS NOT NULL
     AND NOT EXISTS (SELECT 1 FROM sie_imports si WHERE si.id = h.sie_import_id AND si.company_id = :c) LIMIT 1
"""
_UNBALANCED: Final = """
  SELECT h."sourceId" AS source, coalesce(sum(l.debit_amount), 0) AS debit, coalesce(sum(l.credit_amount), 0) AS credit
    FROM jsonb_to_recordset(CAST(:inserted AS jsonb)) AS h(id uuid, "sourceId" text, "voucherNumber" integer)
    JOIN journal_entry_lines l ON l.journal_entry_id = h.id
   GROUP BY h.id, h."sourceId", h."voucherNumber"
  HAVING round(coalesce(sum(l.debit_amount), 0), 2) <> round(coalesce(sum(l.credit_amount), 0), 2) OR round(coalesce(sum(l.debit_amount), 0), 2) <= 0
   ORDER BY h."voucherNumber" LIMIT 1
"""


@as_rpc_error
async def write_sie_job_entries(session: AsyncSession, company_id: Id, user_id: Id, period_id: Id, entries: list[dict[str, Any]]) -> dict[str, Any]:
  """`write_sie_job_entries(p_company_id, p_user_id, p_fiscal_period_id, p_entries)`: post the entries, numbered per series
  in their order, or nothing. An entry's numberGap (crm#1599) holds that many numbers before it, recorded as one
  explained gap (BFNAR 2013:2). The signed-in-user guard has no caller here: only the job's worker writes."""
  async with function_statement_timeout(session, WRITER_TIMEOUT):
    return await _write_entries(session, uid(company_id), uid(user_id), uid(period_id), as_json(entries))


async def _write_entries(session: AsyncSession, company: UUID, user: UUID, period: UUID, entries: str) -> dict[str, Any]:
  if await _first(session, "SELECT 1 FROM fiscal_periods WHERE id = :p AND company_id = :c", p=period, c=company) is None:
    raise RpcError(f"fiscal period {period} does not belong to company {company}", "42501")
  outside = await _first(session, _OUTSIDE_YEAR, entries=entries, p=period, c=company)
  if outside is not None:
    raise RpcError(f"SIE journal entry {outside[0] or '<unknown>'} lies outside the target fiscal period", INVALID)
  receipt: dict[str, Any] = {"inserted_entries": [], "skipped_duplicates": [], "validation_errors": []}
  if entries == "[]":
    return receipt
  without_lines = await _first(session, _WITHOUT_LINES, entries=entries)
  if without_lines is not None:
    raise RpcError(f"SIE journal entry {without_lines[0] or '<unknown>'} has no lines")
  invalid_gap = await _first(session, _INVALID_GAP, entries=entries)
  if invalid_gap is not None:
    raise RpcError(f"SIE journal entry {invalid_gap[0] or '<unknown>'} has an invalid numberGap", INVALID)
  foreign = await _first(session, _FOREIGN_IMPORT, entries=entries, c=company)
  if foreign is not None:
    raise RpcError(f"sie import {foreign[0]} does not belong to company {company}", "42501")

  inserted = await session.scalar(text(_WRITE_ENTRIES), {"entries": entries, "c": company, "u": user, "p": period})
  # The deferred balance trigger would name only the new id.
  unbalanced = await _first(session, _UNBALANCED, inserted=json.dumps(inserted))
  if unbalanced is not None:
    raise RpcError(f"SIE journal entry {unbalanced.source or '<unknown>'} is unbalanced (debit {unbalanced.debit}, credit {unbalanced.credit})")
  await _run(
    session,
    """UPDATE journal_entries SET status = 'posted', commit_method = 'migration',
          committed_actor_type = nullif(current_setting('app.actor_type', true), ''),
          committed_actor_label = nullif(current_setting('app.actor_label', true), '')
        WHERE id = ANY(CAST(:ids AS uuid[]))""",
    ids=[UUID(entry["id"]) for entry in inserted],
  )
  return {**receipt, "inserted_entries": inserted}


# A voucher the year already holds: another chunk's or import's at this ordinal, or a posted one with its source series and
# number (for an append, only from the same source system), unless it is this very voucher with the same content.
_CONFLICTING: Final = """
  SELECT e->>'sourceId' FROM jsonb_array_elements(CAST(:payload AS jsonb)) e
    JOIN journal_entries j ON j.company_id = :c AND j.fiscal_period_id = :p
     AND ((j.import_batch_id = :i AND j.source_ordinal = (e->>'sourceOrdinal')::integer)
       OR (j.source_type = 'import' AND j.status = 'posted' AND j.source_voucher_series = e->>'sourceSeries'
         AND j.source_voucher_number = (e->>'sourceNumber')::integer
         AND (CAST(:base AS uuid) IS NULL OR j.import_batch_id = :i OR EXISTS (
           SELECT 1 FROM sie_imports b WHERE b.id = j.import_batch_id AND b.company_id = :c
              AND (b.migration_documentation->>'sourceSystem') IS NOT DISTINCT FROM CAST(:program AS text)))))
   WHERE j.import_batch_id IS DISTINCT FROM :i OR j.source_ordinal IS DISTINCT FROM (e->>'sourceOrdinal')::integer
      OR j.source_content_hash IS DISTINCT FROM
         encode(extensions.digest((e - 'sieImportId' - 'sourceOrdinal' - 'numberGap')::text, 'sha256'), 'hex')
   LIMIT 1
"""
_FOREIGN_ACCOUNT: Final = """
  SELECT 1 FROM jsonb_array_elements(CAST(:payload AS jsonb)) e, LATERAL jsonb_array_elements(e->'lines') l
   WHERE NOT EXISTS (SELECT 1 FROM chart_of_accounts a
                      WHERE a.company_id = :c AND a.account_number = l->>'account_number' AND a.id = (l->>'account_id')::uuid) LIMIT 1
"""
_WRITTEN_AND_NEW: Final = """
  SELECT (SELECT CAST(coalesce(jsonb_agg(e ORDER BY ord), CAST('[]' AS jsonb)) AS text)
            FROM jsonb_array_elements(CAST(:payload AS jsonb)) WITH ORDINALITY p(e, ord)
           WHERE NOT EXISTS (SELECT 1 FROM journal_entries WHERE import_batch_id = :i AND source_ordinal = (e->>'sourceOrdinal')::integer)) AS new,
         (SELECT coalesce(jsonb_agg(jsonb_build_object('id', j.id, 'sourceId', e->>'sourceId', 'sourceOrdinal', j.source_ordinal,
                   'series', j.voucher_series, 'voucherNumber', j.voucher_number, 'sourceType', j.source_type)), CAST('[]' AS jsonb))
            FROM jsonb_array_elements(CAST(:payload AS jsonb)) e
            JOIN journal_entries j ON j.import_batch_id = :i AND j.source_ordinal = (e->>'sourceOrdinal')::integer) AS written
"""


@as_rpc_error
async def import_sie_chunk(
  session: AsyncSession, company_id: Id, import_id: Id, worker_id: Id, attempt: int, phase: Literal["vouchers", "finalize"], chunk_no: int
) -> dict[str, Any]:
  """`import_sie_chunk(...)`: write one prepared chunk and its receipt `{inserted_entries}`. A chunk already written
  answers its receipt; chunks are written in order."""
  await apply_rpc_statement_timeout(session, "import_sie_chunk")
  job = await lock_sie_execution(session, company_id, import_id, worker_id, attempt)
  company, batch = job["company_id"], job["id"]
  chunk = (
    (
      await _run(
        session,
        """SELECT id, state, result, CAST(payload AS text) AS payload FROM sie_import_chunks
            WHERE import_id = :i AND phase = :phase AND chunk_no = :n FOR UPDATE""",
        i=batch,
        phase=phase,
        n=chunk_no,
      )
    )
    .mappings()
    .first()
  )
  if chunk is None:
    raise RpcError("SIE chunk not found", "P0002")
  if chunk["state"] == "completed":
    return chunk["result"]
  await _take_writer_slot(session)
  earlier = "SELECT 1 FROM sie_import_chunks WHERE import_id = :i AND phase = :phase AND chunk_no < :n AND state <> 'completed' LIMIT 1"
  if (
    phase not in ("vouchers", "finalize")
    or job["job_phase"] != phase
    or (phase == "vouchers" and chunk_no != job["chunks_done"])
    or await _first(session, earlier, i=batch, phase=phase, n=chunk_no) is not None
  ):
    raise RpcError("SIE chunk is out of order", STALE)
  payload = chunk["payload"]
  if await _first(session, _FOREIGN_ACCOUNT, payload=payload, c=company) is not None:
    raise RpcError("SIE account does not belong to company", "42501")
  base, period = job["base_import_id"], job["fiscal_period_id"]
  conflicting = await _first(
    session,
    _CONFLICTING,
    payload=payload,
    c=company,
    p=period,
    i=batch,
    base=None if base is None else str(base),
    program=job["manifest"].get("source_program"),
  )
  if conflicting is not None:
    raise RpcError(f"SIE conflicting voucher {conflicting[0]}", CHANGED)

  split = (await _run(session, _WRITTEN_AND_NEW, payload=payload, i=batch)).one()
  async with _committing_as(session, _submitted_by(job["manifest"])):
    receipt = await _write_entries(session, company, job_actor(job), period, split.new)
    result = {"inserted_entries": [*split.written, *receipt["inserted_entries"]]}
    await _run(
      session,
      "UPDATE sie_import_chunks SET state = 'completed', result = CAST(:result AS jsonb), completed_at = clock_timestamp() WHERE id = :id",
      result=as_json(result),
      id=chunk["id"],
    )
    vouchers = phase == "vouchers"
    last = vouchers and job["chunks_done"] + 1 == job["chunks_total"]
    await _run(
      session,
      """UPDATE sie_imports SET transactions_count = transactions_count + :n, chunks_done = chunks_done + :chunk,
            job_phase = CASE WHEN :last THEN 'finalize' ELSE job_phase END, job_state = CASE WHEN :last THEN 'finalizing' ELSE job_state END,
            consecutive_failures = 0, error_message = NULL
          WHERE id = :i""",
      n=len(receipt["inserted_entries"]),
      chunk=int(vouchers),
      last=last,
      i=batch,
    )
  return result


def _submitted_by(manifest: Mapping[str, Any]) -> Actor:
  """The actor sealed into the manifest when the import was submitted. A type the ledger does not know is dropped."""
  sealed = manifest.get("commit_actor") or {}
  if sealed.get("type") not in _ACTOR_TYPES:
    return None, None
  return sealed["type"], (sealed.get("label") or "")[:200]


# ── Undoing ──────────────────────────────────────────────────────────


# Numbers per series, the mirrored verifikat and their lines. Amounts in currency change sign, as reverse_entry does.
def _storno_sql(order: str) -> str:
  return f"""
    WITH counts AS (
      SELECT voucher_series, count(*)::integer n FROM journal_entries WHERE id = ANY(CAST(:ids AS uuid[])) GROUP BY voucher_series
    ), reserved AS (
      INSERT INTO voucher_sequences(company_id, user_id, fiscal_period_id, voucher_series, last_number)
        SELECT :c, :u, :p, voucher_series, n FROM counts ORDER BY voucher_series
        ON CONFLICT (company_id, fiscal_period_id, voucher_series) DO UPDATE
          SET last_number = voucher_sequences.last_number+EXCLUDED.last_number, updated_at = now()
        RETURNING voucher_series, last_number
    ), originals AS (
      SELECT j.*, r.last_number-c.n+row_number() OVER (PARTITION BY j.voucher_series ORDER BY {order}) number
        FROM journal_entries j JOIN counts c USING (voucher_series) JOIN reserved r USING (voucher_series)
        WHERE j.id = ANY(CAST(:ids AS uuid[]))
    ), headers AS (
      INSERT INTO journal_entries(company_id, user_id, fiscal_period_id, voucher_series, voucher_number, entry_date,
        description, source_type, source_id, reverses_id, status)
        SELECT :c, :u, :p, voucher_series, number::integer, entry_date,
          'Makulering: ' || description,'storno', source_id, id,'draft' FROM originals
        RETURNING id, reverses_id, voucher_number, voucher_series
    ), lines AS (
      INSERT INTO journal_entry_lines(journal_entry_id, account_number, account_id, debit_amount, credit_amount,
        line_description, currency, amount_in_currency, exchange_rate, tax_code, dimensions, sort_order)
        SELECT h.id, l.account_number, l.account_id, greatest(l.credit_amount-l.debit_amount, 0),
          greatest(l.debit_amount-l.credit_amount, 0),'Reversal: ' || coalesce(l.line_description,''), l.currency,
          -l.amount_in_currency, l.exchange_rate, l.tax_code, l.dimensions, l.sort_order
        FROM headers h JOIN journal_entry_lines l ON l.journal_entry_id = h.reverses_id
        RETURNING journal_entry_id
    )
    SELECT jsonb_agg(jsonb_build_object('id', id,'reverses', reverses_id,'number', voucher_number,'series', voucher_series))
      FROM headers
"""


_STORNO_BATCH: Final = _storno_sql("j.source_ordinal")
_STORNO_REPAIR: Final = _storno_sql("j.voucher_number, j.id")


async def _reverse(session: AsyncSession, job: Job, ids: list[UUID], statement: str, actor: Actor) -> list[dict[str, Any]]:
  """Post the stornos of `ids` and mark the originals reversed; the receipt of the pairs."""
  await _run(session, "SELECT 1 FROM journal_entries WHERE id = ANY(CAST(:ids AS uuid[])) ORDER BY id FOR UPDATE", ids=ids)
  changed = (
    "SELECT 1 FROM journal_entries WHERE id = ANY(CAST(:ids AS uuid[])) AND (source_type NOT IN ('import', 'opening_balance') OR status <> 'posted') LIMIT 1"
  )
  if await _first(session, changed, ids=ids) is not None:
    raise RpcError("SIE batch contains a changed or unsupported entry")
  receipt = await session.scalar(text(statement), {"ids": ids, "c": job["company_id"], "u": job_actor(job), "p": job["fiscal_period_id"]})
  await _run(
    session,
    """UPDATE journal_entries SET status = 'posted', commit_method = 'migration', committed_actor_type = CAST(:t AS text),
          committed_actor_label = CAST(:l AS text)
        WHERE id = ANY(CAST(:ids AS uuid[]))""",
    ids=[UUID(pair["id"]) for pair in receipt],
    t=actor[0],
    l=actor[1] if actor[0] else None,
  )
  await _run(
    session,
    """UPDATE journal_entries j SET status = 'reversed', reversed_by_id = (r->>'id')::uuid
         FROM jsonb_array_elements(CAST(:receipt AS jsonb)) r WHERE j.id = (r->>'reverses')::uuid AND j.status = 'posted'""",
    receipt=json.dumps(receipt),
  )
  return receipt


async def _release_ledger_links(session: AsyncSession, company: UUID, ids: list[UUID]) -> None:
  """Bank rows matched to the reversed verifikat, and a year's IB pointer. Documents and audit records stay."""
  given = {"c": company, "ids": ids}
  await _run(
    session,
    """SELECT 1 FROM transactions t WHERE t.company_id = :c
          AND (t.journal_entry_id = ANY(CAST(:ids AS uuid[])) OR EXISTS (SELECT 1 FROM transaction_voucher_links l
                 WHERE l.transaction_id = t.id AND l.company_id = :c AND l.journal_entry_id = ANY(CAST(:ids AS uuid[]))))
        ORDER BY t.id FOR UPDATE""",
    **given,
  )
  linked = list(
    await session.scalars(
      text("SELECT DISTINCT transaction_id FROM transaction_voucher_links WHERE company_id = :c AND journal_entry_id = ANY(CAST(:ids AS uuid[]))"), given
    )
  )
  await _run(
    session,
    """DELETE FROM transaction_voucher_links WHERE company_id = :c AND transaction_id IN (
          SELECT id FROM transactions WHERE company_id = :c AND journal_entry_id = ANY(CAST(:ids AS uuid[])))""",
    **given,
  )
  await _run(
    session,
    """UPDATE transactions SET journal_entry_id = NULL, is_business = NULL, category = NULL, reconciliation_method = NULL
        WHERE company_id = :c AND journal_entry_id = ANY(CAST(:ids AS uuid[]))""",
    **given,
  )
  await _run(session, "DELETE FROM transaction_voucher_links WHERE company_id = :c AND journal_entry_id = ANY(CAST(:ids AS uuid[]))", **given)
  # A partly reversed split no longer explains the transaction: its remaining bank-line slices go too, as reverse_entry
  # does for a single storno.
  await _run(
    session,
    """DELETE FROM transaction_voucher_links WHERE company_id = :c AND transaction_id IN (
          SELECT t.id FROM transactions t JOIN transaction_voucher_links l ON l.transaction_id = t.id AND l.company_id = :c
           WHERE t.company_id = :c AND t.id = ANY(CAST(:linked AS uuid[])) AND t.journal_entry_id IS NULL
           GROUP BY t.id, t.amount HAVING bool_and(l.role = 'bank_line') AND abs(round(sum(l.allocated_amount) - t.amount, 2)) > 0.005)""",
    c=company,
    linked=linked,
  )
  await _run(
    session,
    """UPDATE transactions t SET is_business = NULL, category = NULL, reconciliation_method = NULL
        WHERE t.company_id = :c AND t.id = ANY(CAST(:linked AS uuid[])) AND t.journal_entry_id IS NULL
          AND NOT EXISTS (SELECT 1 FROM transaction_voucher_links l WHERE l.company_id = :c AND l.transaction_id = t.id)""",
    c=company,
    linked=linked,
  )


async def _clear_opening_balance(session: AsyncSession, company: UUID, ids: list[UUID]) -> None:
  where = "WHERE company_id = :c AND opening_balance_entry_id = ANY(CAST(:ids AS uuid[]))"
  await _run(session, f"UPDATE fiscal_periods SET opening_balances_set = false {where}", c=company, ids=ids)
  await _run(session, f"UPDATE fiscal_periods SET opening_balance_entry_id = NULL {where}", c=company, ids=ids)


async def _release_invoices(session: AsyncSession, job: Job, ids: list[UUID]) -> None:
  """An invoice booked or paid by a reversed verifikat reads unbooked again (crm#2010), unless a replacement import waits
  behind the undo: it brings the same verifikat back, and the migration linker moves the link to the live copy."""
  waiting = "SELECT 1 FROM sie_imports WHERE supersedes_import_id = :i AND company_id = :c AND job_state NOT IN ('undone', 'failed') LIMIT 1"
  if await _first(session, waiting, i=job["id"], c=job["company_id"]) is not None:
    return
  for table, column in (
    ("invoices", "journal_entry_id"),
    ("supplier_invoices", "registration_journal_entry_id"),
    ("supplier_invoices", "payment_journal_entry_id"),
  ):
    await _run(session, f"UPDATE {table} SET {column} = NULL WHERE company_id = :c AND {column} = ANY(CAST(:ids AS uuid[]))", c=job["company_id"], ids=ids)


async def _save_undo_receipt(session: AsyncSession, job: Job, chunk_no: int, receipt: list[dict[str, Any]], **extra: Any) -> None:
  await _run(
    session,
    """INSERT INTO sie_import_chunks (import_id, company_id, user_id, phase, chunk_no, payload_hash, state, result, completed_at)
       VALUES (:i, :c, :u, 'undo', :n, encode(extensions.digest(CAST(CAST(:receipt AS jsonb) AS text), 'sha256'), 'hex'), 'completed',
               CAST(:result AS jsonb), clock_timestamp())""",
    i=job["id"],
    c=job["company_id"],
    u=job_actor(job),
    n=chunk_no,
    receipt=json.dumps(receipt),
    result=json.dumps({"entries": receipt, **extra}),
  )


async def _finish_undo(session: AsyncSession, job: Job) -> dict[str, Any]:
  await _run(
    session,
    "UPDATE sie_imports SET job_state = 'undone', status = 'replaced', worker_id = NULL, lease_until = NULL, error_message = NULL WHERE id = :i",
    i=job["id"],
  )
  await release_year(session, job)
  return {"reversed": 0, "done": True}


# Whole verifikat, at most 500 of them and 2 000 lines.
_NEXT_BATCH: Final = """
  WITH candidates AS (
    SELECT j.id, j.source_ordinal, (SELECT count(*) FROM journal_entry_lines l WHERE l.journal_entry_id = j.id) n
      FROM journal_entries j WHERE j.import_batch_id = :i AND j.company_id = :c AND j.status = 'posted' ORDER BY j.source_ordinal LIMIT 500
  ), sized AS (SELECT *, sum(n) OVER (ORDER BY source_ordinal) total FROM candidates)
  SELECT id, source_ordinal FROM sized WHERE total <= 2000 ORDER BY source_ordinal
"""
# The next step that changed names or VAT defaults (account_names 50 000 on, vat_defaults 70 000 on) not restored yet.
_NEXT_RESTORE: Final = """
  SELECT c.chunk_no, c.payload_hash, c.result FROM sie_import_chunks c WHERE c.import_id = :i AND c.phase = 'prepare'
     AND ((c.chunk_no >= 50000 AND c.chunk_no < 60000) OR (c.chunk_no >= 70000 AND c.chunk_no < 80000))
     AND NOT EXISTS (SELECT 1 FROM sie_import_chunks u WHERE u.import_id = :i AND u.phase = 'undo' AND u.chunk_no = 100000 + c.chunk_no)
   ORDER BY c.chunk_no LIMIT 1
"""


@as_rpc_error
async def undo_sie_import_chunk(session: AsyncSession, company_id: Id, import_id: Id, worker_id: Id, attempt: int) -> dict[str, Any]:
  """`undo_sie_import_chunk(...)`: reverse the import's next verifikat with stornos, at most 2 000 lines, and release what
  they were matched to. When none are left the account names and VAT defaults the import changed are restored, where they
  still are what it wrote, one step at a time; then the job is undone and its year released. `{reversed, done}`."""
  job = await lock_sie_execution(session, company_id, import_id, worker_id, attempt)
  if job["job_phase"] != "undo" or job["job_kind"] != "import":
    raise RpcError("SIE job is not undoing")
  company = job["company_id"]
  actor: Actor = (job["undo_actor_type"], job["undo_actor_label"])
  async with function_statement_timeout(session, WRITER_TIMEOUT), _committing_as(session, actor):
    await _take_writer_slot(session)
    batch = (await _run(session, _NEXT_BATCH, i=job["id"], c=company)).all()
    if not batch:
      if await _first(session, "SELECT 1 FROM journal_entries WHERE import_batch_id = :i AND status = 'posted' LIMIT 1", i=job["id"]) is not None:
        raise RpcError("SIE undo voucher exceeds 2000 lines")
      changed = await _first(session, _NEXT_RESTORE, i=job["id"])
      if changed is None:
        return await _finish_undo(session, job)
      await _restore_accounts(session, job, changed)
      return {"reversed": 0, "done": False}
    ids = [row.id for row in batch]
    receipt = await _reverse(session, job, ids, _STORNO_BATCH, actor)
    await _release_ledger_links(session, company, ids)
    await _release_invoices(session, job, ids)
    await _clear_opening_balance(session, company, ids)
    await _save_undo_receipt(session, job, batch[0].source_ordinal, receipt)
    return {"reversed": len(ids), "done": False}


async def _restore_accounts(session: AsyncSession, job: Job, changed: Any) -> None:
  result = changed.result or {}
  await _run(
    session,
    """UPDATE chart_of_accounts a SET account_name = r->>'from' FROM jsonb_array_elements(CAST(:rows AS jsonb)) r
        WHERE a.company_id = :c AND a.account_number = r->>'accountNumber' AND a.account_name = r->>'to'""",
    rows=json.dumps(result.get("renamed") or []),
    c=job["company_id"],
  )
  await _run(
    session,
    """UPDATE chart_of_accounts a SET default_vat_treatment = r->>'fromTreatment', default_vat_rate = (r->>'fromRate')::numeric
         FROM jsonb_array_elements(CAST(:rows AS jsonb)) r
        WHERE a.company_id = :c AND a.account_number = r->>'accountNumber'
          AND a.default_vat_treatment IS NOT DISTINCT FROM r->>'toTreatment' AND a.default_vat_rate IS NOT DISTINCT FROM (r->>'toRate')::numeric""",
    rows=json.dumps(result.get("vatDefaults") or []),
    c=job["company_id"],
  )
  await _run(
    session,
    """INSERT INTO sie_import_chunks (import_id, company_id, user_id, phase, chunk_no, payload_hash, state, result, completed_at)
       VALUES (:i, :c, :u, 'undo', :n, :hash, 'completed', jsonb_build_object('accountNamesRestored', true), clock_timestamp())""",
    i=job["id"],
    c=job["company_id"],
    u=job_actor(job),
    n=100_000 + changed.chunk_no,
    hash=changed.payload_hash,
  )


# ── A reviewed duplicate repair ──────────────────────────────────────

_REFERENCES: Final = (
  "accrual_schedule_installments.journal_entry_id",
  "accrual_schedules.origin_journal_entry_id",
  "agi_declarations.tax_payment_journal_entry_id",
  "assets.disposal_journal_entry_id",
  "depreciation_schedules.journal_entry_id",
  "document_attachments.journal_entry_id",
  "document_attachments.journal_entry_line_id",
  "expense_claims.journal_entry_id",
  "expense_payout_batches.journal_entry_id",
  "fiscal_periods.closing_entry_id",
  "fiscal_periods.opening_balance_entry_id",
  "invoice_inbox_items.created_journal_entry_id",
  "invoice_payments.journal_entry_id",
  "invoice_reminders.fee_journal_entry_id",
  "invoices.journal_entry_id",
  "journal_entries.correction_of_id",
  "journal_entries.reversed_by_id",
  "journal_entries.reverses_id",
  "journal_entry_no_doc_required.journal_entry_id",
  "mileage_trips.journal_entry_id",
  "rot_rut_payout_requests.reclaim_journal_entry_id",
  "rot_rut_payout_requests.settlement_journal_entry_id",
  "salary_runs.avgifter_entry_id",
  "salary_runs.pension_entry_id",
  "salary_runs.salary_entry_id",
  "salary_runs.vacation_entry_id",
  "sie_imports.opening_balance_entry_id",
  "skattekonto_transactions.journal_entry_id",
  "skattekonto_transactions.suggested_journal_entry_id",
  "stripe_payment_events.journal_entry_id",
  "stripe_payouts.journal_entry_id",
  "supplier_invoice_payments.journal_entry_id",
  "supplier_invoices.payment_journal_entry_id",
  "supplier_invoices.registration_journal_entry_id",
  "transaction_voucher_links.journal_entry_id",
  "transactions.journal_entry_id",
  "transactions.potential_journal_entry_id",
  "vacation_year_closures.adjustment_entry_id",
  "webshop_orders.journal_entry_id",
  "webshop_orders.manually_booked_journal_entry_id",
)
# What a reversed duplicate may still have: documents stay on it, bank matches are released.
_REPAIRABLE_LINKS: Final = (
  "document_attachments.journal_entry_id",
  "document_attachments.journal_entry_line_id",
  "transactions.journal_entry_id",
  "transaction_voucher_links.journal_entry_id",
  "journal_entry_no_doc_required.journal_entry_id",
)


def repair_content_hash_sql(entry: str) -> str:
  """`sie_repair_content_hash(p_entry_id)` as a subquery: the hash of a verifikat's date, text, lines and corrections, NULL
  for one that is gone. `entry` is a column of the outer query or a bound parameter."""
  return f"""(
    SELECT encode(extensions.digest(CAST(jsonb_build_object('date', h.entry_date, 'description', h.description,
      'lines', (SELECT jsonb_agg(line ORDER BY line::text) FROM (
          SELECT to_jsonb(hl) - 'id' - 'journal_entry_id' - 'created_at' - 'sort_order' AS line
            FROM journal_entry_lines hl WHERE hl.journal_entry_id = h.id) x),
      'corrections', (SELECT coalesce(jsonb_agg(to_jsonb(hr) - 'id' - 'journal_entry_id' - 'created_at' - 'sie_import_id' ORDER BY hr.created_at),
          CAST('[]' AS jsonb)) FROM journal_entry_rattelse_log hr WHERE hr.journal_entry_id = h.id)) AS text), 'sha256'), 'hex')
      FROM journal_entries h WHERE h.id = {entry})"""


def _reference_sql(reference: str, entry: str) -> str:
  table, column = reference.split(".")
  through_line = column == "journal_entry_line_id"
  source = f"{table} r JOIN journal_entry_lines rl ON rl.id = r.{column}" if through_line else f"{table} r"
  return f"""SELECT '{reference}' AS relationship, coalesce(to_jsonb(r)->>'id', to_jsonb(r)->>'journal_entry_id') AS record_id,
      encode(extensions.digest(to_jsonb(r)::text, 'sha256'), 'hex') AS record_hash FROM {source}
     WHERE {"rl.journal_entry_id" if through_line else f"r.{column}"} = {entry}"""


def repair_entry_links_sql(entry: str) -> str:
  """`sie_repair_entry_links(p_entry_id)` as a subquery: every record that refers to a verifikat, with its hash."""
  union = "\n    UNION ALL ".join(_reference_sql(reference, entry) for reference in _REFERENCES)
  return f"(SELECT coalesce(jsonb_agg(to_jsonb(links) ORDER BY relationship, record_id), CAST('[]' AS jsonb)) FROM (\n    {union}) links)"


_NEXT_REPAIRS: Final = """
  WITH candidates AS (
    SELECT i.*, (SELECT count(*) FROM journal_entry_lines l WHERE l.journal_entry_id = i.reverse_entry_id) n
      FROM sie_duplicate_repair_items i WHERE i.import_id = :i AND i.reversal_id IS NULL AND i.cancelled_at IS NULL ORDER BY ordinal LIMIT 200
  ), sized AS (SELECT *, sum(n) OVER (ORDER BY ordinal) total FROM candidates)
  SELECT reverse_entry_id, keep_entry_id, ordinal FROM sized WHERE total <= 2000 ORDER BY ordinal
"""
_REVIEW_CHANGED: Final = f"""
  SELECT i.reverse_entry_id FROM sie_duplicate_repair_items i
    JOIN journal_entries d ON d.id = i.reverse_entry_id JOIN journal_entries k ON k.id = i.keep_entry_id
   WHERE i.import_id = :i AND i.reverse_entry_id = ANY(CAST(:ids AS uuid[]))
     AND (d.status <> 'posted' OR k.status <> 'posted' OR d.company_id <> :c OR k.company_id <> :c OR d.fiscal_period_id <> :p OR k.fiscal_period_id <> :p
       OR {repair_content_hash_sql("d.id")} IS DISTINCT FROM i.content_hash
       OR {repair_content_hash_sql("k.id")} IS DISTINCT FROM i.content_hash
       OR {repair_entry_links_sql("d.id")} IS DISTINCT FROM i.reverse_links
       OR {repair_entry_links_sql("k.id")} IS DISTINCT FROM i.keep_links) LIMIT 1
"""
_DEPENDENT: Final = """
  SELECT 1 FROM sie_duplicate_repair_items i, LATERAL jsonb_array_elements(i.reverse_links) l
   WHERE i.import_id = :i AND i.reverse_entry_id = ANY(CAST(:ids AS uuid[])) AND NOT (l->>'relationship' = ANY(CAST(:allowed AS text[]))) LIMIT 1
"""


@as_rpc_error
async def undo_sie_duplicate_repair_chunk(session: AsyncSession, company_id: Id, import_id: Id, worker_id: Id, attempt: int) -> dict[str, Any]:
  """`undo_sie_duplicate_repair_chunk(...)`: reverse the next verifikat a reviewed duplicate repair names, each still as it
  was reviewed beside the copy that stays. Support stages the repair, so the platform is the stornos' actor. While they are
  written app.sie_repair_job names the job to the triggers that guard an import's verifikat. `{reversed, done}`."""
  job = await lock_sie_execution(session, company_id, import_id, worker_id, attempt)
  if job["job_kind"] != "duplicate_repair" or job["job_phase"] != "undo":
    raise RpcError("SIE job is not a reviewed repair")
  company, batch = job["company_id"], job["id"]
  async with function_statement_timeout(session, WRITER_TIMEOUT), _committing_as(session, _REPAIR_ACTOR):
    await _take_writer_slot(session)
    items = (await _run(session, _NEXT_REPAIRS, i=batch)).all()
    if not items:
      left = "SELECT 1 FROM sie_duplicate_repair_items WHERE import_id = :i AND reversal_id IS NULL AND cancelled_at IS NULL LIMIT 1"
      if await _first(session, left, i=batch) is not None:
        raise RpcError("SIE repair voucher exceeds 2000 lines", INVALID)
      return await _finish_undo(session, job)
    ids = [item.reverse_entry_id for item in items]
    both = [*ids, *(item.keep_entry_id for item in items)]
    await _run(session, "SELECT 1 FROM journal_entries WHERE id = ANY(CAST(:ids AS uuid[])) ORDER BY id FOR UPDATE", ids=both)
    changed = await _first(session, _REVIEW_CHANGED, i=batch, ids=ids, c=company, p=job["fiscal_period_id"])
    if changed is not None:
      raise RpcError(f"SIE repair review changed for voucher {changed[0]}", STALE)
    if await _first(session, _DEPENDENT, i=batch, ids=ids, allowed=list(_REPAIRABLE_LINKS)) is not None:
      raise RpcError("SIE repair has a dependent record requiring separate review", STALE)
    async with sanctioned(session, sie_repair_job=batch):
      receipt = await _reverse(session, job, ids, _STORNO_REPAIR, _REPAIR_ACTOR)
      await _release_ledger_links(session, company, ids)
      await _clear_opening_balance(session, company, ids)
      await _run(
        session,
        """UPDATE sie_duplicate_repair_items i SET reversal_id = (r->>'id')::uuid
             FROM jsonb_array_elements(CAST(:receipt AS jsonb)) r WHERE i.import_id = :i AND i.reverse_entry_id = (r->>'reverses')::uuid""",
        receipt=json.dumps(receipt),
        i=batch,
      )
      await _save_undo_receipt(session, job, items[0].ordinal, receipt, reviewHash=job["manifest"].get("reviewHash"))
      await _run(session, "UPDATE sie_imports SET chunks_done = chunks_done + :n WHERE id = :i", n=len(ids), i=batch)
    return {"reversed": len(ids), "done": False}
