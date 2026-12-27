"""src/lib/invoices/complete-invoice-rows.ts: the shared writer for completed migrated invoices and their
behandlingshistorik, with the RPCs it calls (db_objects invoicing, python_service), ported statement by statement:
complete_invoice_rows (20260906135730), complete_invoice_rows_with_history and finish_invoice_completion
(20260921120903) and lock_invoice_completion_work (20260921073428).

Two writers put rows under migrated sales invoices: the migration wizard and the hourly row-completion pass. The RPC
is their one write path: it locks the invoice, inserts the rows only while the invoice has none, and applies the
optional header VAT split in the same transaction, so a concurrent writer for the same invoice queues on the lock and
then finds the rows (#2313). Every invoice whose rows were written gets one InvoiceRowsCompleted event (BFL 5 kap
11 §, BFNAR 2013:2 p. 9.16) in the same transaction: a history failure rolls the rows back.

Caller gate: Accounted trusted the service role (auth.uid() NULL) and pinned every other caller to auth.uid() with a
write role in the company. Here the caller is the session's acting user (api.common.db context); a session without
one is the trusted worker path, as in the other ported RPCs (numbering, parties). Each RPC runs in a savepoint, as it
ran as one statement: a RAISE becomes RpcError.

PII boundary: the event payload carries UUIDs, counts, amounts and enum strings only. Invoice numbers are left out: a
ten-digit number trips the personnummer guard in prepare_processing_history_row.
"""

import json
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.audit.processing_history import AppendEventInput, prepare_processing_history_row
from api.common.db.context import current_db_context
from api.common.execution_budget import query_in_execution_budget
from api.parties.rpc import RpcError, as_rpc

# Registered in processing_event_types by migration 20260906210100.
INVOICE_ROWS_COMPLETED_EVENT: Final = "InvoiceRowsCompleted"

_ROW_COLUMNS = ("sort_order", "description", "quantity", "unit", "unit_price", "line_total", "vat_rate", "vat_amount", "line_type")
_REQUIRED_COLUMNS = ("description", "line_total", "vat_rate", "vat_amount")
_HEADER_COLUMNS = ("subtotal", "subtotal_sek", "vat_amount", "vat_amount_sek", "vat_rate", "vat_treatment")
_COMPLETION_SOURCES = ("migration-wizard", "complete-invoice-lines")
_COMPLETION_PROVIDERS = ("fortnox", "visma", "briox", "bokio", "bjornlunden", "wint")
_FAILURE_OUTCOMES = ("unmatched", "ambiguous", "provider_empty", "total_mismatch", "rows_mismatch", "failed")


class InvoiceHeaderVatSplit(TypedDict):
  """The six invoice columns the RPC may rewrite: all present or none."""

  subtotal: Any
  subtotal_sek: Any
  vat_amount: Any
  vat_amount_sek: Any
  vat_rate: Any
  vat_treatment: str


class InvoiceHeaderVatSnapshot(TypedDict):
  """What the trail records of a header split; the SEK twins are derived, not evidence."""

  subtotal: Any
  vat_amount: Any
  vat_rate: Any
  vat_treatment: str | None


@dataclass(frozen=True, slots=True)
class CompleteInvoiceRowsTrail:
  source: str
  """Which writer: 'migration-wizard' or 'complete-invoice-lines'."""
  provider: str
  """The provider the rows came from ('fortnox', 'briox', ...)."""
  consent_id: str
  """The provider consent the rows were fetched under."""
  correlation_id: str
  """One id per run, shared by every invoice the run completed."""
  actor: Mapping[str, Any]


def _jsonb(value: Any) -> str | None:
  return None if value is None else json.dumps(value, default=str)


def _json_text(value: Any) -> str:
  """jsonb `->>`/`#>>`: a string as itself, any other JSON value as its JSON text."""
  return value if isinstance(value, str) else str(value) if isinstance(value, UUID) else json.dumps(value)


async def _one(session: AsyncSession, sql: str, params: dict[str, Any]) -> Any:
  return (await session.execute(text(sql), params)).scalar_one_or_none()


@asynccontextmanager
async def _function_timeouts(session: AsyncSession, lock_timeout: str = "1s") -> AsyncIterator[None]:
  """The function-level `SET statement_timeout = '8s'` / `SET lock_timeout = '1s'` (`lock_timeout`): set transaction-locally for the
  body and the caller's values restored on the way out (a failure rolls back the RPC's savepoint, which reverts them
  too). A second writer on a locked invoice fails after 1 s instead of queueing without bound."""
  previous = (await session.execute(text("SELECT current_setting('statement_timeout') AS st, current_setting('lock_timeout') AS lt"))).one()
  await session.execute(text("SELECT set_config('statement_timeout', '8s', true), set_config('lock_timeout', :lock, true)"), {"lock": lock_timeout})
  yield
  await session.execute(
    text("SELECT set_config('statement_timeout', :st, true), set_config('lock_timeout', :lt, true)"), {"st": previous.st, "lt": previous.lt}
  )


async def _caller_may_write(session: AsyncSession, company_id: Any) -> bool:
  ctx = current_db_context(session)
  if ctx is None or ctx.user_id is None:
    return True
  member = await _one(
    session,
    "SELECT 1 FROM company_members WHERE company_id = CAST(:c AS uuid) AND user_id = CAST(:u AS uuid) AND role IN ('owner', 'admin', 'member')",
    {"c": str(company_id), "u": str(ctx.user_id)},
  )
  return member is not None


@as_rpc
async def complete_invoice_rows_rpc(session: AsyncSession, company_id: Any, invoice_id: Any, rows: Any, header: Any = None) -> dict[str, Any]:
  """complete_invoice_rows(p_company_id, p_invoice_id, p_rows, p_header): write a migrated invoice's rows (and its
  optional header split) at most once."""
  if not await _caller_may_write(session, company_id):
    return {"ok": False, "code": "FORBIDDEN"}

  if not isinstance(rows, list) or len(rows) == 0:
    return {"ok": False, "code": "NO_ROWS"}
  if any(not isinstance(row, dict) for row in rows):
    return {"ok": False, "code": "INVALID_ROWS"}

  params = {"rows": _jsonb(rows)}
  # Read back through jsonb so the key order is the one the SQL's LIMIT 1 picked.
  bad_key = await _one(
    session,
    """
      SELECT k FROM jsonb_array_elements(CAST(:rows AS jsonb)) AS e, jsonb_object_keys(e) AS k
      WHERE k NOT IN ('sort_order', 'description', 'quantity', 'unit', 'unit_price', 'line_total', 'vat_rate', 'vat_amount', 'line_type')
      LIMIT 1
    """,
    params,
  )
  if bad_key is not None:
    return {"ok": False, "code": "UNKNOWN_COLUMN", "details": {"column": bad_key}}

  # Absent or JSON null: either would otherwise fall through to a default (no fabricated 25 %).
  missing = await _one(
    session,
    """
      SELECT k FROM jsonb_array_elements(CAST(:rows AS jsonb)) AS e, unnest(ARRAY['description', 'line_total', 'vat_rate', 'vat_amount']) AS k
      WHERE NOT (e ? k) OR jsonb_typeof(e -> k) = 'null'
      LIMIT 1
    """,
    params,
  )
  if missing is not None:
    return {"ok": False, "code": "MISSING_REQUIRED", "details": {"column": missing}}

  # All six or nothing: a partial header would null the columns it omits.
  if header is not None and (not isinstance(header, dict) or not all(key in header for key in _HEADER_COLUMNS)):
    return {"ok": False, "code": "INVALID_HEADER"}

  # The per-invoice serialization point: a concurrent writer for the same invoice waits here.
  locked = await _one(
    session, "SELECT id FROM invoices WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid) FOR UPDATE", {"i": str(invoice_id), "c": str(company_id)}
  )
  if locked is None:
    return {"ok": False, "code": "INVOICE_NOT_FOUND"}

  if await _one(session, "SELECT 1 FROM invoice_items WHERE invoice_id = CAST(:i AS uuid) LIMIT 1", {"i": str(invoice_id)}) is not None:
    return {"ok": True, "wrote": False, "rows": 0, "header_updated": False}

  inserted = (
    await session.execute(
      text("""
        INSERT INTO invoice_items (invoice_id, sort_order, description, quantity, unit, unit_price, line_total, vat_rate, vat_amount, line_type)
        SELECT CAST(:i AS uuid), COALESCE(r.sort_order, 0), r.description, COALESCE(r.quantity, 1), COALESCE(r.unit, 'st'),
               COALESCE(r.unit_price, 0), r.line_total, r.vat_rate, r.vat_amount, COALESCE(r.line_type, 'product')
        FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS r(
          sort_order integer, description text, quantity numeric, unit text, unit_price numeric,
          line_total numeric, vat_rate numeric, vat_amount numeric, line_type text
        )
      """),
      {"i": str(invoice_id), **params},
    )
  ).rowcount

  header_updated = False
  if header is not None:
    await session.execute(
      text("""
        UPDATE invoices
        SET subtotal = CAST(CAST(:h AS jsonb) ->> 'subtotal' AS numeric),
            subtotal_sek = CAST(CAST(:h AS jsonb) ->> 'subtotal_sek' AS numeric),
            vat_amount = CAST(CAST(:h AS jsonb) ->> 'vat_amount' AS numeric),
            vat_amount_sek = CAST(CAST(:h AS jsonb) ->> 'vat_amount_sek' AS numeric),
            vat_rate = CAST(CAST(:h AS jsonb) ->> 'vat_rate' AS numeric),
            vat_treatment = CAST(:h AS jsonb) ->> 'vat_treatment'
        WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid)
      """),
      {"h": _jsonb(header), "i": str(invoice_id), "c": str(company_id)},
    )
    header_updated = True

  return {"ok": True, "wrote": True, "rows": inserted, "header_updated": header_updated}


async def _split(session: AsyncSession, invoice_id: Any, company_id: Any | None, *, for_update: bool) -> str | None:
  """The invoice's VAT split as the jsonb_build_object text the SQL recorded, or None when no row matched."""
  scope = " AND company_id = CAST(:c AS uuid)" if company_id is not None else ""
  lock = " FOR UPDATE" if for_update else ""
  return await _one(
    session,
    f"""
      SELECT CAST(jsonb_build_object('subtotal', subtotal, 'vat_amount', vat_amount, 'vat_rate', vat_rate, 'vat_treatment', vat_treatment) AS text)
      FROM invoices WHERE id = CAST(:i AS uuid){scope}{lock}
    """,
    {"i": str(invoice_id), "c": str(company_id) if company_id is not None else None},
  )


@as_rpc
async def complete_invoice_rows_with_history_rpc(
  session: AsyncSession, company_id: Any, invoice_id: Any, rows: Any, header: Any = None, event: Mapping[str, Any] | None = None
) -> dict[str, Any]:
  """complete_invoice_rows_with_history: the rows, the optional header and the InvoiceRowsCompleted event in one
  transaction, with complete_invoice_rows' authorization and lock."""
  async with _function_timeouts(session):
    return await _complete_with_history(session, company_id, invoice_id, rows, header, event)


async def _complete_with_history(
  session: AsyncSession, company_id: Any, invoice_id: Any, rows: Any, header: Any, event: Mapping[str, Any] | None
) -> dict[str, Any]:
  ctx = current_db_context(session)
  caller = ctx.user_id if ctx is not None else None
  if not await _caller_may_write(session, company_id):
    return {"ok": False, "code": "FORBIDDEN"}
  before_split = await _split(session, invoice_id, company_id, for_update=True)
  if before_split is None:
    return {"ok": False, "code": "INVOICE_NOT_FOUND"}
  r = await complete_invoice_rows_rpc(session, company_id, invoice_id, rows, header)
  if not r.get("ok") or not r.get("wrote"):
    return r

  if (
    event is None
    or str(event.get("company_id")) != str(company_id)
    or str(event.get("aggregate_id")) != str(invoice_id)
    or event.get("event_type") != INVOICE_ROWS_COMPLETED_EVENT
  ):
    raise RpcError("INVOICE_COMPLETION_EVENT_INVALID")
  payload = event.get("payload") or {}
  source = payload.get("source")
  provider_name = payload.get("provider")
  consent_id = payload.get("consent_id")
  if (source or "") not in _COMPLETION_SOURCES or (provider_name or "") not in _COMPLETION_PROVIDERS:
    raise RpcError("INVOICE_COMPLETION_EVENT_INVALID")
  consent = await _one(
    session,
    "SELECT 1 FROM provider_consents WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND provider = :p",
    {"id": None if consent_id is None else str(consent_id), "c": str(company_id), "p": provider_name},
  )
  if consent is None:
    raise RpcError("INVOICE_COMPLETION_EVENT_INVALID")

  # Session callers cannot forge another actor or append arbitrary PII fields.
  actor = event.get("actor") or {}
  if caller is not None:
    event_actor: dict[str, Any] = {"type": "user", "id": str(caller)}
  elif actor.get("type") == "user":
    actor_id = actor.get("id")
    # `(p_event#>>'{actor,id}')::uuid`: a missing id stays JSON null, a non-uuid raises 22P02 as the plpgsql did.
    cast_id = await _one(session, "SELECT CAST(CAST(:id AS text) AS uuid)", {"id": None if actor_id is None else _json_text(actor_id)})
    event_actor = {"type": "user", "id": None if cast_id is None else str(cast_id)}
  elif actor.get("type") == "cron":
    event_actor = {"type": "cron", "id": "complete-invoice-lines"}
  else:
    raise RpcError("INVOICE_COMPLETION_EVENT_INVALID")

  after_split = None
  if r.get("header_updated"):
    after_split = await _split(session, invoice_id, None, for_update=False)
  else:
    before_split = None

  event_id = str(event["event_id"])
  await session.execute(
    text("""
      INSERT INTO processing_history (event_id, company_id, correlation_id, aggregate_type, aggregate_id, event_type,
        payload, payload_schema_version, actor, occurred_at)
      VALUES (CAST(:e AS uuid), CAST(:c AS uuid), CAST(CAST(:corr AS text) AS uuid), 'Invoice', CAST(:i AS uuid), 'InvoiceRowsCompleted',
        jsonb_build_object('source', CAST(:source AS text), 'provider', CAST(:provider AS text), 'consent_id', CAST(:consent AS uuid),
          'rows', CAST(:r AS jsonb) -> 'rows', 'header_updated', CAST(:r AS jsonb) -> 'header_updated',
          'header_before', CAST(:before AS jsonb), 'header_after', CAST(:after AS jsonb)),
        1, CAST(:actor AS jsonb), clock_timestamp())
    """),
    {
      "e": event_id,
      "c": str(company_id),
      "corr": None if event.get("correlation_id") is None else _json_text(event["correlation_id"]),
      "i": str(invoice_id),
      "source": source,
      "provider": provider_name,
      "consent": str(consent_id),
      "r": _jsonb(r),
      "before": before_split,
      "after": after_split,
      "actor": _jsonb(event_actor),
    },
  )
  return {**r, "event_id": event_id}


async def lock_invoice_completion_work(session: AsyncSession, company_id: Any, worker_id: Any) -> dict[str, Any]:
  """lock_invoice_completion_work: the company's completion work row under the caller's live lease."""
  row = (
    (
      await session.execute(
        text("SELECT *, lease_until < clock_timestamp() AS lease_expired FROM invoice_completion_work WHERE company_id = CAST(:c AS uuid) FOR UPDATE"),
        {"c": str(company_id)},
      )
    )
    .mappings()
    .one_or_none()
  )
  if row is None:
    # SELECT ... INTO STRICT on no row.
    raise RpcError("query returned no rows", "P0002")
  if str(row["worker_id"]) != str(worker_id) or row["lease_expired"]:
    raise RpcError("INVOICE_COMPLETION_LEASE_LOST")
  consent_live = await _one(
    session,
    "SELECT 1 FROM provider_consents WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND status = 1",
    {"id": None if row["consent_id"] is None else str(row["consent_id"]), "c": str(company_id)},
  )
  if consent_live is None:
    raise RpcError("PROVIDER_AUTH_EXPIRED")
  return dict(row)


@as_rpc
async def finish_invoice_completion(
  session: AsyncSession,
  company_id: Any,
  worker_id: Any,
  invoice_id: Any,
  outcome: str,
  rows: Any = None,
  header: Any = None,
  event: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """finish_invoice_completion: one invoice's outcome under the cron's fenced lease, with a durable receipt that a
  retry of the same run replays."""
  async with _function_timeouts(session):
    return await _finish(session, company_id, worker_id, invoice_id, outcome, rows, header, event)


async def _finish(
  session: AsyncSession, company_id: Any, worker_id: Any, invoice_id: Any, outcome: str, rows: Any, header: Any, event: Mapping[str, Any] | None
) -> dict[str, Any]:
  await lock_invoice_completion_work(session, company_id, worker_id)
  if (
    await _one(session, "SELECT 1 FROM invoices WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid)", {"i": str(invoice_id), "c": str(company_id)})
    is None
  ):
    raise RpcError("INVOICE_NOT_FOUND")
  prior = (
    await session.execute(
      text(
        """
        SELECT run_id, attempts, CAST(receipt AS text) AS receipt FROM invoice_completion_entries
        WHERE company_id = CAST(:c AS uuid) AND invoice_id = CAST(:i AS uuid)
        """
      ),
      {"c": str(company_id), "i": str(invoice_id)},
    )
  ).one_or_none()
  if prior is not None and str(prior.run_id) == str(worker_id) and prior.receipt is not None:
    return json.loads(prior.receipt)

  r: dict[str, Any] = {}
  event_uuid: str | None = None
  if rows is not None:
    if event is None or event.get("correlation_id") is None or str(event.get("correlation_id")) != str(worker_id):
      raise RpcError("INVOICE_COMPLETION_EVENT_INVALID")
    r = await complete_invoice_rows_with_history_rpc(session, company_id, invoice_id, rows, header, event)
    if not r.get("ok"):
      raise RpcError(f"INVOICE_COMPLETION_WRITE_FAILED: {r.get('code') or ''}")
    outcome = "written" if r.get("wrote") else "already_filled"
    event_uuid = r.get("event_id")
  elif outcome not in _FAILURE_OUTCOMES:
    raise RpcError("INVOICE_COMPLETION_OUTCOME_INVALID")

  # The end condition: an outcome that is not progress counts as one try, and the last allowed try parks the invoice for
  # good (next_attempt_at 'infinity'), its outcome kept as the reason.
  tries = 0 if outcome in ("written", "already_filled") else (prior.attempts if prior is not None else 0) + 1
  gave_up = tries >= (24 if outcome == "failed" else 7)
  receipt = {"status": outcome, "rows": int(r.get("rows") or 0), "headerUpdated": bool(r.get("header_updated")), "eventId": event_uuid}
  if gave_up:
    receipt |= {"gaveUp": True, "attempts": tries}
  await session.execute(
    text("""
      INSERT INTO invoice_completion_entries (company_id, invoice_id, next_attempt_at, outcome, run_id, receipt, attempts)
      VALUES (CAST(:c AS uuid), CAST(:i AS uuid),
              CASE WHEN :gave_up THEN 'infinity'::timestamptz
                ELSE clock_timestamp() + CASE WHEN :o = 'failed' THEN interval '1 hour' ELSE interval '1 day' END END,
              :o, CAST(:w AS uuid), CAST(:receipt AS jsonb), :tries)
      ON CONFLICT (company_id, invoice_id) DO UPDATE SET next_attempt_at = EXCLUDED.next_attempt_at,
        outcome = EXCLUDED.outcome, run_id = EXCLUDED.run_id, receipt = EXCLUDED.receipt, attempts = EXCLUDED.attempts
    """),
    {
      "c": str(company_id),
      "i": str(invoice_id),
      "o": outcome,
      "w": str(worker_id),
      "receipt": _jsonb(receipt),
      "gave_up": gave_up,
      "tries": tries,
    },
  )
  return receipt


# ── src/lib/invoices/complete-invoice-rows.ts ──────────────────────────────────────────────────────────────────────


def _snapshot_of(split: Mapping[str, Any] | None) -> InvoiceHeaderVatSnapshot | None:
  if not split:
    return None
  return {
    "subtotal": split.get("subtotal"),
    "vat_amount": split.get("vat_amount"),
    "vat_rate": split.get("vat_rate"),
    "vat_treatment": split.get("vat_treatment"),
  }


def _completed_event(
  company_id: Any, invoice_id: Any, trail: CompleteInvoiceRowsTrail, rows: int, header_updated: bool, header: Any, header_before: Any
) -> AppendEventInput:
  return AppendEventInput(
    company_id=str(company_id),
    correlation_id=trail.correlation_id,
    aggregate_type="Invoice",
    aggregate_id=str(invoice_id),
    event_type=INVOICE_ROWS_COMPLETED_EVENT,
    payload={
      "source": trail.source,
      "provider": trail.provider,
      "consent_id": trail.consent_id,
      "rows": rows,
      "header_updated": header_updated,
      "header_before": _snapshot_of(header_before) if header_updated else None,
      "header_after": _snapshot_of(header) if header_updated else None,
    },
    actor=trail.actor,
    occurred_at=datetime.now(UTC),
  )


async def complete_invoice_rows(
  session: AsyncSession,
  *,
  company_id: Any,
  invoice_id: Any,
  rows: Sequence[Mapping[str, Any]],
  trail: CompleteInvoiceRowsTrail,
  header: InvoiceHeaderVatSplit | None = None,
  header_before: InvoiceHeaderVatSnapshot | None = None,
  completion_worker_id: Any = None,
) -> dict[str, Any]:
  """Write a completed invoice's rows (the invoice_items columns per row; invoice_id is stamped by the RPC) with its
  one InvoiceRowsCompleted event. {status: 'written', rows, headerUpdated, eventId} when they landed together,
  {status: 'already_filled'} when another writer filled the invoice first, {status: 'failed', reason} when the RPC
  errored or refused. With a fenced cron lease (`completion_worker_id`), the durable receipt is the answer and a
  failure to confirm it raises."""
  row_list = [dict(row) for row in rows]
  prepared = prepare_processing_history_row(_completed_event(company_id, invoice_id, trail, len(row_list), header is not None, header, header_before))
  if completion_worker_id:
    try:
      return await query_in_execution_budget(
        finish_invoice_completion(session, company_id, completion_worker_id, invoice_id, "written", row_list, header, prepared)
      )
    except RpcError as error:
      raise RuntimeError(f"Completion receipt not confirmed: {error.message}") from error

  try:
    outcome = await query_in_execution_budget(complete_invoice_rows_with_history_rpc(session, company_id, invoice_id, row_list, header, prepared))
  except RpcError as error:
    return {"status": "failed", "reason": error.message}
  if not outcome or not outcome.get("ok"):
    return {"status": "failed", "reason": (outcome or {}).get("code") or "empty RPC response"}
  if not outcome.get("wrote"):
    return {"status": "already_filled"}
  return {
    "status": "written",
    "rows": outcome["rows"] if outcome.get("rows") is not None else len(row_list),
    "headerUpdated": outcome.get("header_updated") is True,
    "eventId": outcome.get("event_id"),
  }
