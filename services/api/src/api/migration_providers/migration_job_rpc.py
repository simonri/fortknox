# ruff: noqa: E501 (the ported SQL keeps its statements on single lines)
"""The migration worker's RPCs (db_objects import_export, python_service), ported statement by statement:
claim_provider_migration_job, save_provider_migration_page, skip_provider_migration_resource,
commit_provider_migration_records, commit_provider_migration_followup, commit_provider_migration_source_rate_links,
advance_provider_migration_job and release_provider_migration_job, with their helpers. The RPCs of the wizard's routes are
api.migration_providers.migration_jobs.

A RAISE is an RpcError and undoes the call's savepoint. Every write call is fenced by lock_provider_migration_job: the
worker, the attempt and the lease must still be the job's. A mapped row keeps the provider's columns and is written through
jsonb_populate_record, as the SQL did, so Postgres reads each value into its column's type."""

import re
from collections.abc import Mapping, Sequence
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.common.invariants.org_number import party_org_key
from api.invoices.complete_invoice_rows import complete_invoice_rows_rpc
from api.migration_providers.provider_errors import ProviderRefusalReason
from api.parties.rpc import RpcError, as_rpc
from api.supplier_invoices import service as supplier_invoices
from api.supplier_invoices.bokio_completion_rpc import _jsonb as to_jsonb

type Job = dict[str, Any]
"""A migration_jobs row."""
type Record = Mapping[str, Any]
"""What the worker prepared for one chunk, under the keys the SQL read."""

_MAX_RECORDS: Final = 25
_MAX_PAGE_RECORDS: Final = 1000
_ROW_TABLES: Final = ("customers", "suppliers", "invoices", "supplier_invoices", "supplier_invoice_items")


async def _all(session: AsyncSession, sql: str, **params: Any) -> list[dict[str, Any]]:
  return [dict(row) for row in (await session.execute(text(sql), params)).mappings()]


async def _one(session: AsyncSession, sql: str, **params: Any) -> dict[str, Any] | None:
  rows = await _all(session, sql, **params)
  return rows[0] if rows else None


async def _strict(session: AsyncSession, sql: str, **params: Any) -> dict[str, Any]:
  """SELECT ... INTO STRICT."""
  row = await _one(session, sql, **params)
  if row is None:
    raise RpcError("query returned no rows", "P0002")
  return row


async def _run(session: AsyncSession, sql: str, **params: Any) -> None:
  await session.execute(text(sql), params)


async def _exists(session: AsyncSession, query: str, **params: Any) -> bool:
  return bool((await session.execute(text(f"SELECT EXISTS({query})"), params)).scalar_one())


async def _ids(session: AsyncSession, query: str, **params: Any) -> list[Any]:
  """`array_agg(id)` of a query that selects at most two ids: more than one is ambiguous."""
  found = list((await session.execute(text(query), params)).scalars())
  if len(found) > 1:
    raise RpcError("MIGRATION_INVOICE_AMBIGUOUS")
  return found


def _failure(error: DBAPIError | RpcError) -> tuple[str, str]:
  """MESSAGE_TEXT and SQLSTATE of a refused record."""
  if isinstance(error, RpcError):
    return error.message, error.code
  return pg_error_message(error), pg_error_code(error) or "XX000"


async def lock_provider_migration_job(session: AsyncSession, job_id: Any, worker_id: Any, attempt: int) -> Job:
  job = await _strict(
    session,
    "SELECT *, lease_until < clock_timestamp() AS lapsed FROM migration_jobs WHERE id = CAST(CAST(:id AS text) AS uuid) FOR UPDATE",
    id=str(job_id),
  )
  if job["state"] != "running" or str(job["worker_id"]) != str(worker_id) or job["attempt"] != attempt or job.pop("lapsed"):
    raise RpcError("MIGRATION_LEASE_LOST")
  if not await _exists(
    session,
    "SELECT 1 FROM company_members WHERE company_id = :c AND user_id = :u AND role IN ('owner', 'admin', 'member')",
    c=job["company_id"],
    u=job["user_id"],
  ):
    raise RpcError("MIGRATION_WRITE_FORBIDDEN")
  if not await _exists(
    session, "SELECT 1 FROM provider_consents WHERE id = :id AND company_id = :c AND status IN (0, 1)", id=job["consent_id"], c=job["company_id"]
  ):
    raise RpcError("PROVIDER_AUTH_EXPIRED")
  await _run(session, "UPDATE migration_jobs SET lease_until = clock_timestamp() + interval '5 minutes' WHERE id = :id", id=job["id"])
  return job


# ── Claim, release, advance ──────────────────────────────────────────────────────────────────────────────────────

_PROGRESS: Final = """
  SELECT concat_ws('/', j.phase, j.resource_index, j.next_page,
    (SELECT coalesce(string_agg(c.state || ':' || c.n, ',' ORDER BY c.state), '')
       FROM (SELECT state, count(*) AS n FROM migration_job_chunks WHERE job_id = j.id GROUP BY state) c)) FROM migration_jobs j WHERE j.id = :id"""
"""provider_migration_progress: what a claim compares to see whether the job moved."""


@as_rpc
async def claim_provider_migration_job(session: AsyncSession, worker_id: Any, job_id: Any = None) -> Job | None:
  """The next job due, or `job_id` when it is, leased for five minutes under a new attempt; None when there is none.

  Every release clears the lease, so a 'running' job that still has a lapsed one was never released: its worker was ended.
  Such a claim counts as a failure unless the job moved since the last one, and the fifth in a row parks the job
  (needs_attention, MIGRATION_LEASE_LAPSED), which is handed out in that state for the worker to report."""
  job = await _one(
    session,
    """SELECT * FROM migration_jobs
        WHERE state IN ('queued', 'running', 'retry_wait') AND (CAST(CAST(:id AS text) AS uuid) IS NULL OR id = CAST(CAST(:id AS text) AS uuid))
          AND (lease_until IS NULL OR lease_until < clock_timestamp())
          AND (next_attempt_at IS NULL OR next_attempt_at <= clock_timestamp())
        ORDER BY updated_at, id LIMIT 1 FOR UPDATE SKIP LOCKED""",
    id=None if job_id is None else str(job_id),
  )
  if job is None:
    return None
  mark = (await session.execute(text(_PROGRESS), {"id": job["id"]})).scalar_one()
  failures, error_code = job["failures"], job["error_code"]
  if job["state"] == "running" and job["lease_until"] is not None:
    if job["claim_mark"] != mark:
      failures, error_code = 0, None
    elif failures >= 4:
      return await _strict(
        session,
        """UPDATE migration_jobs SET state = 'needs_attention', worker_id = NULL, lease_until = NULL, next_attempt_at = NULL,
                  failures = failures + 1, error_code = 'MIGRATION_LEASE_LAPSED' WHERE id = :id RETURNING *""",
        id=job["id"],
      )
    else:
      failures, error_code = failures + 1, "MIGRATION_LEASE_LAPSED"
  return await _strict(
    session,
    """UPDATE migration_jobs SET state = 'running', worker_id = CAST(CAST(:worker AS text) AS uuid), attempt = attempt + 1,
              lease_until = clock_timestamp() + interval '5 minutes', next_attempt_at = NULL,
              failures = :failures, error_code = :error_code, claim_mark = :mark WHERE id = :id RETURNING *""",
    worker=str(worker_id),
    failures=failures,
    error_code=error_code,
    mark=mark,
    id=job["id"],
  )


@as_rpc
async def release_provider_migration_job(
  session: AsyncSession, job_id: Any, worker_id: Any, attempt: int, *, error_code: str | None = None, retry_seconds: int = 0
) -> None:
  """Hand the job back: 'queued' without an error code, 'needs_attention' for a negative delay, else 'retry_wait' for at most
  an hour. Needs no usable consent: an auth failure must itself be recorded."""
  await _run(
    session,
    """UPDATE migration_jobs SET worker_id = NULL, lease_until = NULL, error_code = CAST(:code AS text),
              failures = CASE WHEN CAST(:code AS text) IS NULL THEN 0 ELSE failures + 1 END,
              state = CASE WHEN CAST(:code AS text) IS NULL THEN 'queued' WHEN CAST(:retry AS integer) < 0 THEN 'needs_attention' ELSE 'retry_wait' END,
              next_attempt_at = CASE WHEN CAST(:retry AS integer) > 0 THEN clock_timestamp() + make_interval(secs => LEAST(CAST(:retry AS integer), 3600)) ELSE NULL END
        WHERE id = CAST(CAST(:id AS text) AS uuid) AND worker_id = CAST(CAST(:worker AS text) AS uuid) AND attempt = :attempt AND state = 'running'""",
    code=error_code,
    retry=retry_seconds,
    id=str(job_id),
    worker=str(worker_id),
    attempt=attempt,
  )


_NEXT_PHASE: Final = {"import": ("pending", "link"), "link": ("imported", "reconcile"), "reconcile": ("linked", "settle")}


@as_rpc
async def advance_provider_migration_job(session: AsyncSession, job_id: Any, worker_id: Any, attempt: int) -> None:
  """On to the next phase, once no record waits in this one. Past the last phase the job is completed, or needs attention
  when a record does, and its consent is accepted."""
  job = await lock_provider_migration_job(session, job_id, worker_id, attempt)
  waiting, following = _NEXT_PHASE.get(job["phase"], ("planned", None))
  if job["phase"] not in (*_NEXT_PHASE, "settle") or await _exists(
    session, "SELECT 1 FROM migration_job_chunks WHERE job_id = :j AND state = :s", j=job["id"], s=waiting
  ):
    raise RpcError("MIGRATION_PHASE_NOT_FINISHED")
  if following is not None:
    await _run(session, "UPDATE migration_jobs SET phase = :phase WHERE id = :j", phase=following, j=job["id"])
    return
  await _run(
    session,
    """UPDATE migration_jobs SET state = CASE WHEN EXISTS(SELECT 1 FROM migration_job_chunks WHERE job_id = :j AND state = 'needs_attention')
              THEN 'needs_attention' ELSE 'completed' END, phase = 'completed', worker_id = NULL, lease_until = NULL WHERE id = :j""",
    j=job["id"],
  )
  await _run(session, "UPDATE provider_consents SET status = 1 WHERE id = :c AND status = 0", c=job["consent_id"])


# ── Discovery ────────────────────────────────────────────────────────────────────────────────────────────────────


def _at_cursor(job: Job, resource: str, page: int) -> bool:
  index = job["resource_index"]
  current = job["resources"][index - 1] if 1 <= index <= len(job["resources"]) else None
  return job["phase"] == "discover" and current == resource and job["next_page"] == page


_NEXT_RESOURCE: Final = """resource_index = resource_index + 1, next_page = 1,
  phase = CASE WHEN resource_index = cardinality(resources) THEN 'import' ELSE 'discover' END, failures = 0, error_code = NULL"""


@as_rpc
async def save_provider_migration_page(
  session: AsyncSession, job_id: Any, worker_id: Any, attempt: int, resource: str, page: int, records: Sequence[Record], next_page: int | None
) -> None:
  """Save fetched source records ({source_id, payload, payload_hash}) as pending chunks. `next_page` 0: a segment of an
  upstream page, whose cursor stays put; None: the register is listed. Overlapping provider pages may repeat an id: the
  first saved record wins."""
  job = await lock_provider_migration_job(session, job_id, worker_id, attempt)
  if not _at_cursor(job, resource, page):
    raise RpcError("MIGRATION_CURSOR_CONFLICT")
  if len(records) > _MAX_PAGE_RECORDS:
    raise RpcError("MIGRATION_PAGE_TOO_LARGE")
  if records:
    await session.execute(
      text(
        """INSERT INTO migration_job_chunks (job_id, company_id, resource, source_id, resource_order, payload, payload_hash)
           VALUES (:j, :c, :resource, :source_id, :order, :payload, :payload_hash) ON CONFLICT (job_id, resource, source_id) DO NOTHING"""
      ),
      [
        {
          "j": job["id"],
          "c": job["company_id"],
          "resource": resource,
          "order": job["resource_index"],
          "source_id": r["source_id"],
          "payload": r["payload"],
          "payload_hash": r["payload_hash"],
        }
        for r in records
      ],
    )
  if next_page is None:
    await _run(session, f"UPDATE migration_jobs SET {_NEXT_RESOURCE} WHERE id = :j", j=job["id"])
  elif next_page == page + 1:
    await _run(session, "UPDATE migration_jobs SET next_page = :next, failures = 0, error_code = NULL WHERE id = :j", next=next_page, j=job["id"])
  elif next_page != 0:
    raise RpcError("MIGRATION_CURSOR_CONFLICT")


@as_rpc
async def skip_provider_migration_resource(
  session: AsyncSession, job_id: Any, worker_id: Any, attempt: int, resource: str, page: int, reason: ProviderRefusalReason
) -> None:
  """Move past a register the provider refused, recorded with why. Its pages saved before the refusal stay and import."""
  if reason not in ("license", "permission"):
    raise RpcError("MIGRATION_REFUSAL_REASON_INVALID")
  job = await lock_provider_migration_job(session, job_id, worker_id, attempt)
  if not _at_cursor(job, resource, page):
    raise RpcError("MIGRATION_CURSOR_CONFLICT")
  await _run(
    session,
    f"""UPDATE migration_jobs SET refused_resources = refused_resources || jsonb_build_object(CAST(:resource AS text), CAST(:reason AS text)),
               {_NEXT_RESOURCE} WHERE id = :j""",
    resource=resource,
    reason=reason,
    j=job["id"],
  )


# ── Parties ──────────────────────────────────────────────────────────────────────────────────────────────────────


async def insert_provider_migration_row(session: AsyncSession, table: str, row: Mapping[str, Any]) -> Any:
  if table not in _ROW_TABLES:
    raise RpcError("MIGRATION_TABLE_FORBIDDEN")
  if any(not re.fullmatch(r"[a-z_][a-z0-9_]*", key) for key in row):
    raise RpcError(f"unknown column of {table}", "42703")
  columns = sorted(row)
  created = await session.execute(
    text(
      f"INSERT INTO {table} ({', '.join(columns)}) SELECT {', '.join('r.' + c for c in columns)} FROM jsonb_populate_record(NULL::{table}, CAST(:row AS jsonb)) r RETURNING id"
    ),
    {"row": to_jsonb(dict(row))},
  )
  return created.scalar_one()


async def provider_migration_row_referenced(session: AsyncSession, table: str, row_id: Any) -> bool:
  """Whether any foreign key anywhere points at the row."""
  keys = await _all(
    session,
    """SELECT CAST(CAST(c.conrelid AS regclass) AS text) AS tbl, quote_ident(a.attname) AS col
         FROM pg_constraint c
         CROSS JOIN LATERAL generate_subscripts(c.confkey, 1) AS i
         JOIN pg_attribute pa ON pa.attrelid = c.confrelid AND pa.attnum = c.confkey[i] AND pa.attname = 'id'
         JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[i]
        WHERE c.contype = 'f' AND c.confrelid = CAST(CAST(:t AS text) AS regclass)""",
    t=f"public.{table}",
  )
  for key in keys:
    if await _exists(session, f"SELECT 1 FROM {key['tbl']} WHERE {key['col']} = :id", id=row_id):
      return True
  return False


_SOURCE: Final = "company_id = :c AND provider = :p AND account_key = :a AND resource = :r"
"""The company's source map of one register: migration_source_records."""


def _source(job: Job, resource: str) -> dict[str, Any]:
  return {"c": job["company_id"], "p": job["provider"], "a": job["account_key"], "r": resource}


async def _mapped(session: AsyncSession, job: Job, resource: str, source_id: str, *, lock: bool = False) -> Any:
  sql = f"SELECT target_id FROM migration_source_records WHERE {_SOURCE} AND source_id = :s{' FOR UPDATE' if lock else ''}"
  row = await _one(session, sql, **_source(job, resource), s=source_id)
  return row["target_id"] if row else None


async def _claimed_by_another(session: AsyncSession, job: Job, resource: str, target: Any, source_id: str) -> bool:
  return await _exists(
    session, f"SELECT 1 FROM migration_source_records WHERE {_SOURCE} AND target_id = :t AND source_id <> :s", **_source(job, resource), t=target, s=source_id
  )


async def _map(session: AsyncSession, job: Job, resource: str, source_id: str, target: Any) -> None:
  await _run(
    session,
    """INSERT INTO migration_source_records (company_id, user_id, provider, account_key, resource, source_id, target_id)
       VALUES (:c, :u, :p, :a, :r, :s, :t)""",
    **_source(job, resource),
    u=job["user_id"],
    s=source_id,
    t=target,
  )


def _org_key(column: str) -> str:
  """party_org_key over a column: the organisation a card names."""
  return f"COALESCE(public.org_number_key({column}), NULLIF(upper(regexp_replace({column}, '[^0-9A-Za-z]', '', 'g')), ''))"


async def _job(session: AsyncSession, job_id: Any) -> Job:
  return await _strict(session, "SELECT * FROM migration_jobs WHERE id = CAST(CAST(:id AS text) AS uuid)", id=str(job_id))


@as_rpc
async def resolve_provider_migration_party(session: AsyncSession, job_id: Any, resource: str, source_id: str | None, row: Mapping[str, Any]) -> Any:
  """The id of the customer or supplier card a source record lands on. A record with a mapping keeps it. Otherwise it
  adopts a card only on a verified organisation identity (party_org_key; a display name is not identity), one no other
  source party of this connection maps to, unless the id was derived from an invoice; else it creates one."""
  job = await _job(session, job_id)
  if resource not in ("customers", "suppliers") or not source_id:
    raise RpcError("MIGRATION_PARTY_ID_MISSING")
  target = await _mapped(session, job, resource, source_id)
  if target is not None:
    if not await _exists(session, f"SELECT 1 FROM {resource} WHERE id = :t AND company_id = :c", t=target, c=job["company_id"]):
      raise RpcError("MIGRATION_PARTY_CHANGED")
    return target
  candidates = list(
    (
      await session.execute(
        text(
          f"""SELECT id FROM {resource} p WHERE company_id = :c AND {_org_key("org_number")} = :key
                AND (CAST(:derived AS boolean) OR NOT EXISTS(SELECT 1 FROM migration_source_records m WHERE m.company_id = :c AND m.resource = :r
                  AND m.provider = :p AND m.account_key = :a AND m.target_id = p.id AND m.source_id NOT LIKE 'invoice-party:%')) LIMIT 2"""
        ),
        {**_source(job, resource), "key": party_org_key(row.get("org_number")), "derived": source_id.startswith("invoice-party:")},
      )
    ).scalars()
  )
  if len(candidates) > 1:
    raise RpcError("MIGRATION_PARTY_AMBIGUOUS")
  target = candidates[0] if candidates else None
  if target is None:
    target = await insert_provider_migration_row(session, resource, {**row, "company_id": job["company_id"], "user_id": job["user_id"]})
  await _map(session, job, resource, source_id, target)
  return target


@as_rpc
async def adopt_provider_migration_invoice_party(session: AsyncSession, job_id: Any, source_id: str | None, customer_id: Any) -> Any:
  """Map a source customer onto an existing card. When it already maps elsewhere, that customer is folded into the adopted
  one only when it is a duplicate this job created: no verified org number, created by this job's own customers chunk,
  referenced by nothing, and the adopted customer not claimed by another source customer. Otherwise both mappings stay
  untouched and the invoice keeps its customer."""
  job = await _job(session, job_id)
  if not source_id:
    raise RpcError("MIGRATION_PARTY_ID_MISSING")
  mapped = await _mapped(session, job, "customers", source_id, lock=True)
  if mapped is None:
    await _map(session, job, "customers", source_id, customer_id)
    return customer_id
  if str(mapped) == str(customer_id):
    return customer_id
  scope = {**_source(job, "customers"), "s": source_id, "mapped": mapped}
  duplicate = await _one(
    session, "SELECT org_number, created_at, party_id FROM customers WHERE id = :id AND company_id = :c FOR UPDATE", id=mapped, c=scope["c"]
  )
  if (
    duplicate is not None
    and not re.sub(r"[\W_]", "", duplicate["org_number"] or "")
    and duplicate["created_at"] >= job["created_at"]
    and await _exists(
      session,
      "SELECT 1 FROM migration_job_chunks WHERE job_id = :j AND resource = 'customers' AND source_id = :s AND target_id = :mapped",
      j=job["id"],
      s=source_id,
      mapped=mapped,
    )
    and not await _exists(
      session,
      """SELECT 1 FROM migration_source_records WHERE company_id = :c AND resource = :r AND target_id = :mapped
           AND NOT (provider = :p AND account_key = :a AND source_id = :s)""",
      **scope,
    )
    and not await _exists(
      session, "SELECT 1 FROM migration_source_records WHERE company_id = :c AND resource = 'customers' AND target_id = :t", c=scope["c"], t=customer_id
    )
    and not await provider_migration_row_referenced(session, "customers", mapped)
  ):
    await _run(
      session, f"UPDATE migration_source_records SET target_id = :t WHERE {_SOURCE} AND source_id = :s", **_source(job, "customers"), s=source_id, t=customer_id
    )
    await _run(
      session,
      "UPDATE migration_job_chunks SET target_id = :t WHERE job_id = :j AND resource = 'customers' AND target_id = :mapped",
      t=customer_id,
      j=job["id"],
      mapped=mapped,
    )
    await _run(session, "DELETE FROM customers WHERE id = :id AND company_id = :c", id=mapped, c=scope["c"])
    # The party row created alongside the duplicate goes too, if nothing else uses it.
    if duplicate["party_id"] is not None and not await provider_migration_row_referenced(session, "parties", duplicate["party_id"]):
      await _run(session, "DELETE FROM parties WHERE id = :id AND company_id = :c", id=duplicate["party_id"], c=scope["c"])
  return customer_id


# ── Import ───────────────────────────────────────────────────────────────────────────────────────────────────────

_ROW: Final = "CAST(:row AS jsonb)"
_SAME_HEADER: Final = (
  f"""invoice_date = CAST({_ROW}->>'invoice_date' AS date) AND currency = {_ROW}->>'currency' AND total = CAST({_ROW}->>'total' AS numeric)"""
)
_SAME_KIND: Final = f"is_credit_note = COALESCE(CAST({_ROW}->>'is_credit_note' AS boolean), false)"
"""The stored invoice is the document `row` maps: dates, currency and amount, and for a supplier invoice its kind."""


async def _sales_invoice_of_number(session: AsyncSession, job: Job, chunk: Record, record: Record) -> tuple[Any, Any]:
  """(invoice, customer) of a stored invoice with the record's number, mapped from now on; (None, None) without one. A sales
  invoice number is unique per company: it is the record's own identity, so the adoption never goes by the customer the job
  derived for it."""
  number = record["row"].get("invoice_number")
  if not number:
    return None, None
  row = {"row": to_jsonb(dict(record["row"]))}
  stored = await _one(
    session,
    f"SELECT id, customer_id, COALESCE({_SAME_HEADER}, false) AS same_header FROM invoices WHERE company_id = :c AND invoice_number = :n FOR UPDATE",
    c=job["company_id"],
    n=number,
    **row,
  )
  if stored is None:
    return None, None
  if not stored["same_header"]:
    raise RpcError("MIGRATION_INVOICE_NUMBER_TAKEN")
  if await _claimed_by_another(session, job, chunk["resource"], stored["id"], chunk["source_id"]):
    raise RpcError("MIGRATION_INVOICE_AMBIGUOUS")
  party = None
  if stored["customer_id"] is not None:
    party = await adopt_provider_migration_invoice_party(session, job["id"], record.get("party_source_id"), stored["customer_id"])
  await _map(session, job, chunk["resource"], chunk["source_id"], stored["id"])
  return stored["id"], party


async def _fortnox_invoice(session: AsyncSession, job: Job, chunk: Record, target: Any, party: Any, fortnox: str, row: str | None) -> Any:
  """The stored supplier invoice a Fortnox löpnummer names, mapped from now on, or `target`. An import from before
  fortnox_number holds the löpnummer as its supplier number: the same supplier, number and header is that invoice. The same
  supplier and number on another header is refused, never guessed at: it may be that invoice edited here, or another one."""
  if target is None:
    found = await _one(session, "SELECT id FROM supplier_invoices WHERE company_id = :c AND fortnox_number = :f", c=job["company_id"], f=fortnox)
    target = found["id"] if found else None
  if target is None:
    earlier = await _ids(
      session,
      """SELECT id FROM supplier_invoices WHERE company_id = :c AND supplier_id = :party AND fortnox_number IS NULL
           AND supplier_invoice_number = :f LIMIT 2""",
      c=job["company_id"],
      party=party,
      f=fortnox,
    )
    if earlier:
      if not await _exists(session, f"SELECT 1 FROM supplier_invoices WHERE id = :id AND {_SAME_HEADER} AND {_SAME_KIND}", id=earlier[0], row=row):
        raise RpcError("MIGRATION_INVOICE_AMBIGUOUS")
      target = earlier[0]
  if target is not None and await _mapped(session, job, chunk["resource"], chunk["source_id"]) is None:
    if await _claimed_by_another(session, job, chunk["resource"], target, chunk["source_id"]):
      raise RpcError("MIGRATION_INVOICE_AMBIGUOUS")
    await _map(session, job, chunk["resource"], chunk["source_id"], target)
  return target


async def _invoice_on_another_card(session: AsyncSession, job: Job, party: Any, record: Record, fortnox: str, row: str | None) -> Any:
  """The invoice holding a Fortnox löpnummer as its supplier number on another card than the resolved one, or None.

  An import from before fortnox_number put an invoice on the card with the org number the invoice gives, else on the card
  with the name it gives, never by Fortnox's supplier number. The löpnummer is the company's own series at Fortnox, and only
  the same header makes an invoice holding it this record. Such an invoice is adopted only when no verifikat and no payment
  is tied to it and it sits on a card that names the record's supplier: its org number (the one the invoice gives, else the
  one the resolved card has from Fortnox's register), or the name the invoice gives with no other org number. Any other may
  be another invoice, and two cannot be told apart: both are refused for a person, never stored twice."""
  elsewhere = await _ids(
    session,
    f"""SELECT id FROM supplier_invoices WHERE company_id = :c AND fortnox_number IS NULL AND supplier_invoice_number = :f
          AND {_SAME_HEADER} AND {_SAME_KIND} LIMIT 2 FOR UPDATE""",
    c=job["company_id"],
    f=fortnox,
    row=row,
  )
  if not elsewhere:
    return None
  named = record.get("party") or {}
  if not await _exists(
    session,
    f"""SELECT 1 FROM supplier_invoices si JOIN suppliers s ON s.id = si.supplier_id
          CROSS JOIN LATERAL (SELECT COALESCE(CAST(:org_key AS text), (SELECT {_org_key("p.org_number")} FROM suppliers p WHERE p.id = :party)) AS org_key) named
         WHERE si.id = :id AND si.registration_journal_entry_id IS NULL AND si.payment_journal_entry_id IS NULL
           AND NOT EXISTS(SELECT 1 FROM supplier_invoice_payments pay WHERE pay.supplier_invoice_id = si.id)
           AND ({_org_key("s.org_number")} = named.org_key
             OR (NULLIF(lower(btrim(regexp_replace(s.name, '\\s+', ' ', 'g'))), '') = lower(btrim(regexp_replace(CAST(:name AS text), '\\s+', ' ', 'g')))
               AND ({_org_key("s.org_number")} IS NULL OR named.org_key IS NULL)))""",
    org_key=party_org_key(named.get("org_number")),
    party=party,
    id=elsewhere[0],
    name=named.get("name"),
  ):
    raise RpcError("MIGRATION_INVOICE_AMBIGUOUS")
  return elsewhere[0]


async def _stored_invoice(session: AsyncSession, job: Job, party: Any, record: Record, row_data: Mapping[str, Any], fortnox: str | None, sales: bool) -> Any:
  """A stored invoice that is the record: the same party, number, date, currency, amount and kind. Number-less records are
  identified by their source map alone."""
  company_id, row = job["company_id"], to_jsonb(dict(row_data))
  table, number, party_column = ("invoices", "invoice_number", "customer_id") if sales else ("supplier_invoices", "supplier_invoice_number", "supplier_id")
  kind = "" if sales else f"AND {_SAME_KIND}"
  same = await _ids(
    session,
    f"SELECT id FROM {table} WHERE company_id = :c AND {number} = {_ROW}->>'{number}' AND {party_column} = :party AND {_SAME_HEADER} {kind} LIMIT 2",
    c=company_id,
    party=party,
    row=row,
  )
  if same:
    return same[0]
  if not sales and row_data.get("supplier_invoice_number"):
    # One stored by the reused-number rule (_supplier_number_reused) has no number and the source number as its payment
    # reference: the same header is the same invoice on a run that has lost its source map.
    moved = await _ids(
      session,
      f"""SELECT id FROM supplier_invoices WHERE company_id = :c AND supplier_id = :party AND supplier_invoice_number IS NULL
            AND payment_reference = {_ROW}->>'supplier_invoice_number' AND {_SAME_HEADER} AND {_SAME_KIND} LIMIT 2""",
      c=company_id,
      party=party,
      row=row,
    )
    if moved:
      return moved[0]
  if fortnox is not None:
    return await _invoice_on_another_card(session, job, party, record, fortnox, row)
  return None


async def _supplier_number_reused(session: AsyncSession, job: Job, party: Any, row_data: Mapping[str, Any]) -> bool:
  """Whether a live invoice of the supplier holds the record's number and the record is another invoice all the same.

  Mirrors idx_supplier_invoices_company_supplier_number. A number the supplier puts on every invoice (an autogiro or contract
  reference, crm#1039): another invoice date makes it another invoice, stored without a number and with the reference as its
  payment_reference. The same number and date (also against an invoice stored this way), or another payment reference
  already on the record, is refused."""
  number = row_data.get("supplier_invoice_number")
  live = "company_id = :c AND supplier_id = :party AND status NOT IN ('credited', 'reversed')"
  scope = {"c": job["company_id"], "party": party, "n": number}
  if (
    not number
    or (row_data.get("status") or "") in ("credited", "reversed")
    or not await _exists(session, f"SELECT 1 FROM supplier_invoices WHERE {live} AND supplier_invoice_number = :n", **scope)
  ):
    return False
  reference = row_data.get("payment_reference")
  if (reference and reference != number) or await _exists(
    session,
    f"""SELECT 1 FROM supplier_invoices WHERE {live} AND invoice_date = CAST({_ROW}->>'invoice_date' AS date)
          AND (supplier_invoice_number = :n OR (supplier_invoice_number IS NULL AND payment_reference = :n))""",
    **scope,
    row=to_jsonb(dict(row_data)),
  ):
    raise RpcError("MIGRATION_INVOICE_NUMBER_TAKEN")
  return True


async def _write_items(session: AsyncSession, job: Job, target: Any, record: Record, row_data: Mapping[str, Any], *, sales: bool, was_new: bool) -> None:
  """The record's rows, on an invoice that has none. With an established VAT the header's split follows them."""
  items = list(record["items"])
  vat_unresolved = (record.get("warnings") or {}).get("vatUnresolved") is True
  if sales:
    header = None
    if not vat_unresolved:
      header = {key: row_data.get(key) for key in ("subtotal", "subtotal_sek", "vat_amount", "vat_amount_sek", "vat_rate", "vat_treatment")}
    written = await complete_invoice_rows_rpc(session, job["company_id"], target, items, header)
    if not written.get("ok"):
      raise RpcError(str(written.get("code")))
    if written.get("wrote"):
      payload = {
        "source": "provider-migration-worker",
        "provider": job["provider"],
        "consent_id": job["consent_id"],
        "rows": len(items),
        "header_updated": written["header_updated"],
      }
      await _run(
        session,
        """INSERT INTO processing_history (company_id, correlation_id, aggregate_type, aggregate_id, event_type, payload, actor, occurred_at)
           VALUES (:c, :j, 'Invoice', :t, 'InvoiceRowsCompleted', CAST(:payload AS jsonb), CAST(:actor AS jsonb), clock_timestamp())""",
        c=job["company_id"],
        j=job["id"],
        t=target,
        payload=to_jsonb(payload),
        actor=to_jsonb({"type": "user", "id": job["user_id"]}),
      )
    return
  await _run(session, "SELECT 1 FROM supplier_invoices WHERE id = :t AND company_id = :c FOR UPDATE", t=target, c=job["company_id"])
  if await _exists(session, "SELECT 1 FROM supplier_invoice_items WHERE supplier_invoice_id = :t", t=target):
    return
  if was_new and not vat_unresolved:
    amounts = ", ".join(f"{key} = CAST({_ROW}->>'{key}' AS numeric)" for key in ("subtotal", "subtotal_sek", "vat_amount", "vat_amount_sek"))
    await _run(
      session,
      f"UPDATE supplier_invoices SET {amounts}, vat_treatment = {_ROW}->>'vat_treatment' WHERE id = :t AND company_id = :c",
      row=to_jsonb(dict(row_data)),
      t=target,
      c=job["company_id"],
    )
  for item in items:
    await insert_provider_migration_row(session, "supplier_invoice_items", {**item, "supplier_invoice_id": target})


async def _import_invoice(session: AsyncSession, job: Job, chunk: Record, record: Record) -> None:
  company_id, resource, source_id = job["company_id"], chunk["resource"], chunk["source_id"]
  sales = resource == "salesInvoices"
  table = "invoices" if sales else "supplier_invoices"
  target = await _mapped(session, job, resource, source_id)
  was_new = reused = False
  party = None
  if target is None and sales:
    target, party = await _sales_invoice_of_number(session, job, chunk, record)
  if party is None:
    party = await resolve_provider_migration_party(
      session, job["id"], "customers" if sales else "suppliers", record.get("party_source_id"), record.get("party") or {}
    )
  row_data = {**record["row"], "company_id": company_id, "user_id": job["user_id"], "customer_id" if sales else "supplier_id": party}

  # Fortnox numbers its supplier invoices itself (löpnummer, the chunk's source id), apart from the number the supplier
  # printed. The row keeps it in fortnox_number, and a Fortnox record is recognised by it before anything else (crm#1157).
  fortnox = None
  if job["provider"] == "fortnox" and not sales and source_id.strip(" ") and not source_id.startswith("missing:"):
    fortnox = source_id.strip(" ")
    row_data["fortnox_number"] = fortnox
    target = await _fortnox_invoice(session, job, chunk, target, party, fortnox, to_jsonb(row_data))

  if target is None:
    target = await _stored_invoice(session, job, party, record, row_data, fortnox, sales)
    if target is not None and await _claimed_by_another(session, job, resource, target, source_id):
      raise RpcError("MIGRATION_INVOICE_AMBIGUOUS")
    if target is None:
      if not sales:
        reused = await _supplier_number_reused(session, job, party, row_data)
        if reused:
          row_data |= {"supplier_invoice_number": None, "payment_reference": row_data["supplier_invoice_number"]}
        row_data["arrival_number"] = await supplier_invoices.get_next_arrival_number(session, company_id)
      target = await insert_provider_migration_row(session, table, row_data)
      was_new = True
    await _map(session, job, resource, source_id, target)

  # A stored invoice taken for a Fortnox record carries its löpnummer from now on; one that carries another löpnummer is not
  # this record.
  if fortnox is not None and not was_new:
    if await _exists(session, "SELECT 1 FROM supplier_invoices WHERE id = :t AND fortnox_number <> :f", t=target, f=fortnox):
      raise RpcError("MIGRATION_INVOICE_AMBIGUOUS")
    await _run(
      session,
      "UPDATE supplier_invoices SET fortnox_number = :f WHERE id = :t AND company_id = :c AND fortnox_number IS NULL",
      f=fortnox,
      t=target,
      c=company_id,
    )

  # Never fill a native or adopted document with rows for a different amount.
  if not await _exists(
    session,
    f"SELECT 1 FROM {table} WHERE id = :t AND company_id = :c AND total = CAST({_ROW}->>'total' AS numeric) AND currency = {_ROW}->>'currency'",
    t=target,
    c=company_id,
    row=to_jsonb(row_data),
  ):
    raise RpcError("MIGRATION_INVOICE_CHANGED")
  if record.get("items"):
    await _write_items(session, job, target, record, row_data, sales=sales, was_new=was_new)

  warnings = record.get("warnings")
  if reused:
    warnings = {**(warnings or {}), "numberAsPaymentReference": True}
  await _run(
    session,
    "UPDATE migration_job_chunks SET target_id = :t, state = 'imported', receipt = CAST(:receipt AS jsonb) WHERE id = :id",
    t=target,
    receipt=to_jsonb({"imported": was_new, "link": record.get("link"), "warnings": warnings}),
    id=chunk["id"],
  )


async def _import_record(session: AsyncSession, job: Job, chunk: Record, record: Record) -> None:
  if "skip" in record:
    await _run(
      session,
      "UPDATE migration_job_chunks SET state = 'skipped', receipt = jsonb_build_object('reason', CAST(:reason AS text)) WHERE id = :id",
      reason=record["skip"],
      id=chunk["id"],
    )
    return
  if "error" in record:
    raise RpcError(record["error"])
  if chunk["resource"] in ("customers", "suppliers"):
    target = await resolve_provider_migration_party(session, job["id"], chunk["resource"], chunk["source_id"], record["row"])
    await _run(
      session,
      """UPDATE migration_job_chunks SET state = 'done', target_id = :t, receipt = '{"imported": true}'::jsonb WHERE id = :id""",
      t=target,
      id=chunk["id"],
    )
    return
  await _import_invoice(session, job, chunk, record)


async def _chunk_for_update(session: AsyncSession, job: Job, chunk_id: Any) -> dict[str, Any]:
  return await _strict(
    session, "SELECT * FROM migration_job_chunks WHERE id = CAST(CAST(:id AS text) AS uuid) AND job_id = :j FOR UPDATE", id=str(chunk_id), j=job["id"]
  )


@as_rpc
async def commit_provider_migration_records(session: AsyncSession, job_id: Any, worker_id: Any, attempt: int, records: Sequence[Record]) -> None:
  """Write the import phase's prepared records, each in a savepoint of its own: a refused one is left for a person
  (needs_attention) with its code, and the others land. Only codes are stored: a constraint error can quote the source's
  personal data."""
  job = await lock_provider_migration_job(session, job_id, worker_id, attempt)
  if job["phase"] != "import" or len(records) > _MAX_RECORDS:
    raise RpcError("MIGRATION_PHASE_CONFLICT")
  for record in records:
    chunk = await _chunk_for_update(session, job, record["id"])
    if chunk["state"] != "pending":
      continue
    try:
      async with session.begin_nested():
        await _import_record(session, job, chunk, record)
    except (DBAPIError, RpcError) as error:
      message, sqlstate = _failure(error)
      await _run(
        session,
        "UPDATE migration_job_chunks SET state = 'needs_attention', error_phase = 'import', error_code = :code WHERE id = :id",
        code=message.split("\n", 1)[0] if message.startswith("MIGRATION_") else sqlstate,
        id=chunk["id"],
      )
  await _run(session, "UPDATE migration_jobs SET failures = 0, error_code = NULL WHERE id = :j", j=job["id"])


# ── Link, reconcile, settle ──────────────────────────────────────────────────────────────────────────────────────


def _uuid_text(value: Any) -> str | None:
  return str(value) if value else None


async def _link(session: AsyncSession, job: Job, chunk: Record, record: Record) -> None:
  """Point the invoice at the verifikat that booked it at the source, proven here and never on the worker's word."""
  company_id, target, sales = job["company_id"], chunk["target_id"], chunk["resource"] == "salesInvoices"
  report = record.get("report") or {}
  link = (chunk["receipt"] or {}).get("link") or {}
  entry = _uuid_text(record.get("journal_entry_id"))
  settlement = report.get("linkType") == "settlement"
  if entry is not None:
    scope = {"e": entry, "c": company_id, "t": target}
    if not await _exists(session, "SELECT 1 FROM journal_entries WHERE id = CAST(:e AS uuid) AND company_id = :c AND status = 'posted'", e=entry, c=company_id):
      raise RpcError("MIGRATION_VOUCHER_UNAVAILABLE")
    if await _exists(
      session,
      """SELECT 1 FROM invoices WHERE company_id = :c AND journal_entry_id = CAST(:e AS uuid) AND id <> :t
         UNION ALL
         SELECT 1 FROM supplier_invoices WHERE company_id = :c AND registration_journal_entry_id = CAST(:e AS uuid) AND id <> :t""",
      **scope,
    ):
      raise RpcError("MIGRATION_REGISTRATION_AMBIGUOUS")
    # A matching source ref on several invoices is ambiguous across the whole job, invoices in other batches included.
    same_voucher = await _strict(
      session,
      """SELECT count(*) AS n FROM migration_job_chunks other
           JOIN migration_job_chunks own ON own.id = :chunk
           JOIN journal_entries e ON e.id = CAST(:e AS uuid)
           JOIN fiscal_periods fp ON fp.id = e.fiscal_period_id
          WHERE other.job_id = :j AND other.target_id IS NOT NULL
            AND other.receipt->'link'->'sourceVoucher' = own.receipt->'link'->'sourceVoucher'
            AND COALESCE(CAST(other.receipt#>>'{link,sourceVoucher,date}' AS date), CAST(other.receipt->'link'->>'invoiceDate' AS date))
                BETWEEN fp.period_start AND fp.period_end""",
      chunk=chunk["id"],
      e=entry,
      j=job["id"],
    )
    if same_voucher["n"] > 1:
      raise RpcError("MIGRATION_REGISTRATION_AMBIGUOUS")
    # A link that moves from the reversed copy an SIE re-sync left: only the same source voucher.
    replaced = _uuid_text(report.get("replacesJournalEntryId"))
    if replaced is not None and not await _exists(
      session,
      """SELECT 1 FROM journal_entries rev JOIN journal_entries tgt ON tgt.id = CAST(:e AS uuid) AND tgt.company_id = :c
          WHERE rev.id = CAST(:replaced AS uuid) AND rev.company_id = :c AND rev.status = 'reversed'
            AND rev.fiscal_period_id = tgt.fiscal_period_id AND rev.source_voucher_number = tgt.source_voucher_number
            AND upper(rev.source_voucher_series) = upper(tgt.source_voucher_series)""",
      e=entry,
      c=company_id,
      replaced=replaced,
    ):
      raise RpcError("MIGRATION_VOUCHER_UNAVAILABLE")
    if sales:
      # A draft the source booked was issued there: the link marks it sent in the same row write
      # (invoices_draft_has_no_verifikat). The second UPDATE then finds the link set and changes nothing.
      await _run(
        session,
        """UPDATE invoices SET journal_entry_id = CAST(:e AS uuid), status = 'sent'
            WHERE id = :t AND company_id = :c AND journal_entry_id IS NULL AND status = 'draft'""",
        **scope,
      )
      await _run(
        session,
        """UPDATE invoices SET journal_entry_id = CAST(:e AS uuid)
            WHERE id = :t AND company_id = :c AND (journal_entry_id IS NULL OR journal_entry_id = CAST(:replaced AS uuid))""",
        **scope,
        replaced=replaced,
      )
    elif not settlement:
      await _run(
        session,
        """UPDATE supplier_invoices SET registration_journal_entry_id = CAST(:e AS uuid)
            WHERE id = :t AND company_id = :c AND (registration_journal_entry_id IS NULL OR registration_journal_entry_id = CAST(:replaced AS uuid))""",
        **scope,
        replaced=replaced,
      )
  if job["provider"] == "bokio" and not sales and "bokioSource" in link:
    await _complete_from_bokio(session, job, target, link["bokioSource"], entry if settlement else None)
  await _run(
    session,
    """UPDATE migration_job_chunks SET state = CASE WHEN resource = 'supplierInvoices' THEN 'linked' ELSE 'done' END,
              receipt = (receipt - 'review' - 'previous_error_code') || jsonb_build_object('registration', CAST(:report AS jsonb)) WHERE id = :id""",
    report=to_jsonb(record.get("report")),
    id=chunk["id"],
  )


async def _complete_from_bokio(session: AsyncSession, job: Job, invoice_id: Any, source: Mapping[str, Any], cash_purchase: str | None) -> None:
  """Record what Bokio says about the invoice, and settle it against `cash_purchase`, the voucher of a purchase paid as it
  was booked."""
  stored = await _strict(
    session, "SELECT id, updated_at, total, supplier_id FROM supplier_invoices WHERE id = :id AND company_id = :c", id=invoice_id, c=job["company_id"]
  )
  plan = {"origin": "import", **({"voucher_id": cash_purchase, "voucher_kind": "cash_purchase"} if cash_purchase else {})}
  outcome = await supplier_invoices.complete_bokio_supplier_invoice(
    session,
    job["company_id"],
    job["consent_id"],
    stored["id"],
    job["id"],
    {**source, "supplier_id": str(stored["supplier_id"])},
    {"updated_at": stored["updated_at"], "total": stored["total"], "supplier_id": str(stored["supplier_id"])},
    plan,
    False,
  )
  settled = outcome.get("settlement")
  refused = settled is not None and settled.get("ok") is not True and settled.get("code") not in (None, "ATTACH_SI_SETTLEMENT_ALREADY_LINKED")
  if outcome.get("outcome") == "concurrent_change" or refused:
    raise RpcError("MIGRATION_BOKIO_COMPLETION_REJECTED")


async def _settle(session: AsyncSession, job: Job, chunk: Record) -> None:
  """Link the payment verifikat the reconcile phase planned: one verifikat pays one invoice of the job, and none already
  paid by it."""
  payment = (chunk["receipt"] or {}).get("payment") or {}
  entry = _uuid_text(payment.get("journal_entry_id"))
  if entry is not None:
    planned = await _strict(
      session, "SELECT count(*) AS n FROM migration_job_chunks WHERE job_id = :j AND receipt->'payment'->>'journal_entry_id' = :e", j=job["id"], e=entry
    )
    if planned["n"] > 1 or await _exists(
      session, "SELECT 1 FROM supplier_invoice_payments WHERE company_id = :c AND journal_entry_id = CAST(:e AS uuid)", c=job["company_id"], e=entry
    ):
      raise RpcError("MIGRATION_PAYMENT_AMBIGUOUS")
    linked = await supplier_invoices.link_supplier_invoice_to_voucher(
      session, chunk["target_id"], entry, job["user_id"], job["company_id"], "Provider migration", link_basis=payment.get("link_basis")
    )
    if linked.get("ok") is not True:
      raise RpcError("MIGRATION_PAYMENT_REJECTED")
  await _run(session, "UPDATE migration_job_chunks SET state = 'done', receipt = receipt - 'review' - 'previous_error_code' WHERE id = :id", id=chunk["id"])


async def _follow_up(session: AsyncSession, job: Job, chunk: Record, record: Record) -> None:
  if "error" in record:
    raise RpcError(record["error"])
  if job["phase"] == "link":
    await _link(session, job, chunk, record)
  elif job["phase"] == "reconcile":
    await _run(
      session,
      """UPDATE migration_job_chunks SET state = 'planned',
                receipt = (receipt - 'review' - 'previous_error_code') || jsonb_build_object('payment', CAST(:payment AS jsonb)) WHERE id = :id""",
      payment=to_jsonb(record.get("payment")),
      id=chunk["id"],
    )
  else:
    await _settle(session, job, chunk)


_FOLLOWED_UP_STATE: Final = {"link": "imported", "reconcile": "linked", "settle": "planned"}
_NAMED_CODE: Final = re.compile(r"(?:MIGRATION|BOKIO|PROVIDER)_[A-Z0-9_]+")


@as_rpc
async def commit_provider_migration_followup(session: AsyncSession, job_id: Any, worker_id: Any, attempt: int, records: Sequence[Record]) -> None:
  """The link, reconcile or settle work of imported records, each in a savepoint of its own. A refused one stops for a
  person with its code (a code raised by name keeps that name, anything else its SQLSTATE); the review detail the worker
  sent explains it, and one left from an earlier attempt is cleared."""
  job = await lock_provider_migration_job(session, job_id, worker_id, attempt)
  if job["phase"] not in _FOLLOWED_UP_STATE or len(records) > _MAX_RECORDS:
    raise RpcError("MIGRATION_PHASE_CONFLICT")
  for record in records:
    chunk = await _chunk_for_update(session, job, record["id"])
    if chunk["state"] != _FOLLOWED_UP_STATE[job["phase"]]:
      continue
    try:
      async with session.begin_nested():
        await _follow_up(session, job, chunk, record)
    except (DBAPIError, RpcError) as error:
      message, sqlstate = _failure(error)
      named = _NAMED_CODE.match(message)
      review = record.get("review")
      await _run(
        session,
        """UPDATE migration_job_chunks SET state = 'needs_attention', error_phase = :phase, error_code = :code,
                  receipt = CASE WHEN CAST(:review AS jsonb) IS NOT NULL THEN receipt || jsonb_build_object('review', CAST(:review AS jsonb))
                                 ELSE receipt - 'review' END WHERE id = :id""",
        phase=job["phase"],
        code=named.group() if named else sqlstate,
        review=to_jsonb(review) if isinstance(review, Mapping) else None,
        id=chunk["id"],
      )


@as_rpc
async def commit_provider_migration_source_rate_links(session: AsyncSession, job_id: Any, worker_id: Any, attempt: int, records: Sequence[Record]) -> None:
  """The follow-up of a link batch, then the SEK amount its verifikat books onto each foreign-currency invoice it linked
  (`report.sourceRate`, crm#1039), in one call: all of it lands or none."""
  await commit_provider_migration_followup(session, job_id, worker_id, attempt, records)
  job = await lock_provider_migration_job(session, job_id, worker_id, attempt)
  if job["phase"] != "link":
    raise RpcError("MIGRATION_PHASE_CONFLICT")
  for record in records:
    values = (record.get("report") or {}).get("sourceRate")
    entry = _uuid_text(record.get("journal_entry_id"))
    if not isinstance(values, Mapping) or entry is None:
      continue
    chunk = await _one(
      session,
      "SELECT resource, state, target_id FROM migration_job_chunks WHERE id = CAST(CAST(:id AS text) AS uuid) AND job_id = :j",
      id=str(record["id"]),
      j=job["id"],
    )
    # Only an invoice the follow-up linked takes the verifikat's amount.
    if chunk is None or chunk["state"] not in ("done", "linked") or chunk["target_id"] is None:
      continue
    if chunk["resource"] == "salesInvoices":
      table, link, account, booked, total_sek = "invoices", "journal_entry_id", "151%", "debit_amount - credit_amount", "v.total_sek"
      foreign = "COALESCE(i.currency, 'SEK') <> 'SEK'"
    else:
      table, link, account, booked = "supplier_invoices", "registration_journal_entry_id", "244%", "credit_amount - debit_amount"
      total_sek, foreign = "CASE WHEN i.is_credit_note THEN -v.total_sek ELSE v.total_sek END", "i.currency <> 'SEK'"
    written = await _all(
      session,
      f"""UPDATE {table} i SET exchange_rate = v.rate, exchange_rate_date = v.rate_date, total_sek = v.total_sek,
                 subtotal_sek = v.subtotal_sek, vat_amount_sek = v.vat_amount_sek
            FROM (SELECT CAST(s->>'total' AS numeric) AS total, CAST(s->>'totalSek' AS numeric) AS total_sek, CAST(s->>'exchangeRate' AS numeric) AS rate,
                         CAST(s->>'exchangeRateDate' AS date) AS rate_date, CAST(s->>'subtotalSek' AS numeric) AS subtotal_sek,
                         CAST(s->>'vatAmountSek' AS numeric) AS vat_amount_sek,
                         (SELECT COALESCE(sum({booked}), 0) FROM journal_entry_lines
                           WHERE journal_entry_id = CAST(:e AS uuid) AND account_number LIKE :account) AS booked
                    FROM (SELECT CAST(:source_rate AS jsonb) AS s) given) v
           WHERE i.id = :t AND i.company_id = :c AND i.{link} = CAST(:e AS uuid) AND {foreign} AND i.total = v.total
             AND abs(v.booked - {total_sek}) <= 0.005 AND abs(v.total * v.rate - v.total_sek) <= 0.005 RETURNING i.id""",
      e=entry,
      account=account,
      source_rate=to_jsonb(dict(values)),
      t=chunk["target_id"],
      c=job["company_id"],
    )
    if len(written) != 1:
      raise RpcError("MIGRATION_SOURCE_RATE_CONFLICT")
