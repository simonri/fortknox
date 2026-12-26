"""The rows the behandlingshistorik is built from, as PostgREST's JSON.

`behandlingshistorik_sources` and `behandlingshistorik_decisions` are the RPCs of the same name (migrations 20261023094050,
20261028210000 and 20261123104000; python_service). Both were SECURITY INVOKER, so row level security gave a signed-in non-member
empty arrays: their reads run only when `app.current_user_id() IS NULL OR public.caller_is_company_member(company)`, as
api.common.gl_lines does. Rows no event can come from stay in the database; every array comes unordered, and the report orders its
events itself."""

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.reports.behandlingshistorik_imports import with_repair_outcome
from api.reports.behandlingshistorik_labels import AUDITED_TABLES, GLOBAL_ACTIONS, GLOBAL_AUDITED_TABLES
from api.reports.behandlingshistorik_values import text_of

type JsonRow = dict[str, Any]


def _array(values: Sequence[str]) -> str:
  return f"ARRAY[{', '.join(f"'{value}'" for value in values)}]"


# The exclusion below and the one in _OUTSIDE are the predicates of idx_audit_log_history_window and idx_audit_log_history_entry word
# for word: an edit here without the index leaves it unusable. The window is read in two parts that never share a row, the audited
# tables' rows other than the global actions and then the global actions on any table, so that the table list is an index condition.
_WINDOW = f"""
  SELECT coalesce(json_agg(a), '[]'::json)::text
    FROM (
      SELECT a.*
        FROM public.audit_log a
       WHERE a.company_id = :company_id
         AND a.created_at >= :from_at
         AND a.created_at <= :to_at
         AND a.table_name = ANY ({_array(AUDITED_TABLES)})
         AND a.action <> ALL ({_array(GLOBAL_ACTIONS)})
         AND NOT coalesce(
               (a.table_name = 'journal_entries' AND a.action IN ('INSERT', 'COMMIT'))
               OR (a.table_name = 'journal_entries' AND a.action = 'UPDATE'
                   AND coalesce(a.old_state->>'status', '') NOT IN ('posted', 'reversed')
                   AND coalesce(a.new_state->>'status', '') NOT IN ('posted', 'reversed'))
               OR (a.table_name = 'document_attachments' AND a.action IN ('INSERT', 'UPDATE')),
               false)
      UNION ALL
      SELECT a.*
        FROM public.audit_log a
       WHERE a.company_id = :company_id
         AND a.created_at >= :from_at
         AND a.created_at <= :to_at
         AND a.action = ANY ({_array(GLOBAL_ACTIONS)})
    ) a
"""

_LOGGED_OUTSIDE = """
  SELECT EXISTS (SELECT 1 FROM public.audit_log b WHERE b.company_id = :company_id AND b.created_at < :from_at) AS before,
         EXISTS (SELECT 1 FROM public.audit_log b WHERE b.company_id = :company_id AND b.created_at > :to_at) AS after
"""

_CREATED_INSIDE = """
  SELECT a.record_id
    FROM public.audit_log a
   WHERE a.company_id = :company_id
     AND a.created_at >= CAST(:from_at AS timestamptz) + interval '1 day'
     AND a.created_at <= :to_at
     AND a.table_name = 'journal_entries'
     AND a.action = 'INSERT'
"""

# Fiscal-year mode, outside the window: rows about the period's verifikat (a storno or bokslut after year end), bypassed guards
# naming one, and the receipts of the SIE chunks that imported them (an older year can be imported today).
_OUTSIDE = """
  WITH period_entries AS MATERIALIZED (
    SELECT e.id, e.import_batch_id,
           NOT EXISTS (SELECT 1 FROM unnest(CAST(:created_inside AS uuid[])) AS c(id) WHERE c.id = e.id) AS may_predate_window
      FROM public.journal_entries e
     WHERE e.company_id = :company_id
       AND e.fiscal_period_id = :period_id
  ),
  outside_window AS (
    SELECT a.*
      FROM period_entries pe
     CROSS JOIN LATERAL (
       SELECT a.*
         FROM public.audit_log a
        WHERE a.table_name = 'journal_entries'
          AND a.record_id = pe.id
          AND a.company_id = :company_id
          AND (a.created_at < :from_at OR a.created_at > :to_at)
          AND NOT coalesce(
                a.action IN ('INSERT', 'COMMIT')
                OR (a.action = 'UPDATE'
                    AND coalesce(a.old_state->>'status', '') NOT IN ('posted', 'reversed')
                    AND coalesce(a.new_state->>'status', '') NOT IN ('posted', 'reversed')),
                false)
     ) a
     WHERE CAST(:logged_after AS boolean) OR (CAST(:logged_before AS boolean) AND pe.may_predate_window)
    UNION ALL
    SELECT a.*
      FROM public.audit_log a
     WHERE a.company_id = :company_id
       AND a.action = 'GUARD_BYPASSED'
       AND (a.created_at < :from_at OR a.created_at > :to_at)
       AND a.new_state->>'journal_entry_id' IN (SELECT pe.id::text FROM period_entries pe)
    UNION ALL
    SELECT a.*
      FROM public.audit_log a
     WHERE a.company_id = :company_id
       AND a.table_name = 'sie_import_chunks'
       AND (a.created_at < :from_at OR a.created_at > :to_at)
       AND a.new_state->>'import_id' IN (SELECT pe.import_batch_id::text FROM period_entries pe WHERE pe.import_batch_id IS NOT NULL)
  )
  SELECT coalesce(json_agg(o), '[]'::json)::text
    FROM (SELECT DISTINCT ON (w.id) w.* FROM outside_window w ORDER BY w.id) o
"""

_RATTELSE = """
  SELECT coalesce(json_agg(r), '[]'::json)::text
    FROM public.journal_entry_rattelse_log r
   WHERE r.company_id = :company_id
     AND ((r.created_at >= :from_at AND r.created_at <= :to_at)
          OR (CAST(:fiscal_year AS boolean) AND r.journal_entry_id IN (
                SELECT e.id FROM public.journal_entries e WHERE e.company_id = :company_id AND e.fiscal_period_id = :period_id)))
"""

_ENTRIES = """
  SELECT coalesce(json_agg(t), '[]'::json)::text
    FROM (
      SELECT e.id, e.voucher_series, e.voucher_number, e.entry_date, e.description, e.source_type,
             e.status, e.committed_at, e.user_id, e.committed_actor_type, e.committed_actor_label,
             e.commit_method, e.reverses_id, e.correction_of_id, e.import_batch_id,
             e.committed_auth_role, e.committed_auth_uid
        FROM public.journal_entries e
       WHERE e.company_id = :company_id
         AND e.fiscal_period_id = :period_id
         AND (CAST(:fiscal_year AS boolean)
              OR (e.committed_at >= :from_at AND e.committed_at < CAST(:to_at AS timestamptz) + interval '1 millisecond')
              OR e.id::text = ANY (CAST(:entry_refs AS text[])))
    ) t
"""


async def _caller_may_read(session: AsyncSession, company_id: UUID | str) -> bool:
  guard = text("SELECT app.current_user_id() IS NULL OR public.caller_is_company_member(CAST(:c AS uuid))")
  return bool((await session.execute(guard, {"c": str(company_id)})).scalar_one())


async def _json(session: AsyncSession, sql: str, params: Mapping[str, Any]) -> list[JsonRow]:
  return json.loads((await session.execute(text(sql), params)).scalar_one())


async def behandlingshistorik_sources(
  session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str, from_at: datetime, to_at: datetime, fiscal_year: bool
) -> dict[str, list[JsonRow]]:
  """{entries, audit, audit_outside, rattelse}. Fiscal-year mode returns every verifikat of the period and the rows about them whenever
  they were logged; date-range mode the verifikat committed in the window and the ones the window's rows look up by id."""
  if not await _caller_may_read(session, company_id):
    return {"entries": [], "audit": [], "audit_outside": [], "rattelse": []}
  window = {"company_id": str(company_id), "from_at": from_at, "to_at": to_at}
  period = {**window, "period_id": str(fiscal_period_id)}
  audit = await _json(session, _WINDOW, window)
  audit_outside: list[JsonRow] = []
  if fiscal_year:
    logged = (await session.execute(text(_LOGGED_OUTSIDE), window)).one()
    created_inside = (await session.execute(text(_CREATED_INSIDE), window)).scalars().all() if logged.before else []
    outside = {**period, "created_inside": list(created_inside), "logged_before": logged.before, "logged_after": logged.after}
    audit_outside = await _json(session, _OUTSIDE, outside)
  rattelse = await _json(session, _RATTELSE, {**period, "fiscal_year": fiscal_year})
  refs = [] if fiscal_year else [*_looked_up_entries(audit), *(row["journal_entry_id"] for row in rattelse)]
  entries = await _json(session, _ENTRIES, {**period, "fiscal_year": fiscal_year, "entry_refs": refs})
  return {"entries": entries, "audit": audit, "audit_outside": audit_outside, "rattelse": rattelse}


def _looked_up_entries(audit: Sequence[JsonRow]) -> list[str]:
  """The verifikat the window's rows name: the storno of a reversal, and those a bypassed guard booked or flagged."""
  refs: list[str | None] = []
  for row in audit:
    state = row["new_state"] if isinstance(row["new_state"], dict) else {}
    if row["action"] == "REVERSE" and row["table_name"] == "journal_entries":
      refs.append(text_of(state.get("reversed_by_id")))
    elif row["action"] == "GUARD_BYPASSED":
      candidates = state.get("candidates")
      found = [state, *(candidates if isinstance(candidates, list) else [])]
      refs += [text_of(item.get("journal_entry_id")) for item in found if isinstance(item, dict)]
  return [ref for ref in refs if ref]


_OPERATION_COLUMNS = """o.id, o.operation_type, o.actor_type, o.actor_id, o.actor_label, o.risk_level, o.agent_metadata, o.created_at,
                 o.resolved_at, o.journal_entry_id, o.registration_journal_entry_id"""

_DECISIONS = f"""
  WITH decision_rows AS MATERIALIZED (
    SELECT s.id, s.kind, s.transaction_id, s.inbox_item_id, s.document_id, s.suggestions,
           s.acted_on, s.final, s.outcome, s.actor_type, s.resolved_by, s.created_at,
           s.rule_version, s.policy_version, s.input_hash, s.checks, s.confidence_band,
           s.pending_operation_id, s.agent_reason
      FROM public.suggestion_log s
     WHERE s.company_id = :company_id
       AND ((s.created_at >= :from_at AND s.created_at <= :to_at)
            OR (CAST(:fiscal_year AS boolean) AND s.final->>'journal_entry_id' IN (
                  SELECT e.id::text FROM public.journal_entries e WHERE e.company_id = :company_id AND e.fiscal_period_id = :period_id)))
  ),
  -- booked_entry_id(): final is an object whose journal_entry_id is a non-empty string. legacy: the row names no staged operation.
  booked AS MATERIALIZED (
    SELECT DISTINCT d.final->>'journal_entry_id' AS entry_id, d.pending_operation_id IS NULL AS legacy
      FROM decision_rows d
     WHERE jsonb_typeof(d.final) = 'object'
       AND jsonb_typeof(d.final->'journal_entry_id') = 'string'
       AND d.final->>'journal_entry_id' <> ''
  ),
  company_operations AS NOT MATERIALIZED (
    SELECT po.id, po.operation_type, po.actor_type, po.actor_id, po.actor_label, po.risk_level,
           po.agent_metadata, po.created_at, po.resolved_at, po.status,
           po.result_data->>'journal_entry_id' AS journal_entry_id,
           po.result_data->>'registration_journal_entry_id' AS registration_journal_entry_id
      FROM public.pending_operations po
     WHERE po.company_id = :company_id
  )
  SELECT
    (SELECT coalesce(json_agg(d), '[]'::json)::text FROM decision_rows d) AS rows,
    (SELECT coalesce(json_agg(t), '[]'::json)::text
       FROM (
         SELECT e.id, e.voucher_series, e.voucher_number, e.status, e.committed_actor_type, e.committed_actor_label, e.commit_method
           FROM public.journal_entries e
          WHERE e.company_id = :company_id
            -- The reader looks vouchers up by the string it holds, and the ids it gets back are canonical: no other string can match.
            AND e.id IN (
                  SELECT b.entry_id::uuid FROM booked b
                   WHERE b.entry_id ~ '^[0-9a-f]{{8}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{12}}$')
       ) t) AS entries,
    (SELECT coalesce(json_agg(t), '[]'::json)::text
       FROM (
         SELECT {_OPERATION_COLUMNS}
           FROM company_operations o
          WHERE o.id IN (SELECT d.pending_operation_id FROM decision_rows d WHERE d.pending_operation_id IS NOT NULL)
       ) t) AS operations,
    (SELECT coalesce(json_agg(t), '[]'::json)::text
       FROM (
         SELECT {_OPERATION_COLUMNS}
           FROM company_operations o
          WHERE o.status = 'committed' AND o.journal_entry_id IN (SELECT b.entry_id FROM booked b WHERE b.legacy)
          ORDER BY o.id
       ) t) AS legacy_by_entry,
    (SELECT coalesce(json_agg(t), '[]'::json)::text
       FROM (
         SELECT {_OPERATION_COLUMNS}
           FROM company_operations o
          WHERE o.status = 'committed' AND o.registration_journal_entry_id IN (SELECT b.entry_id FROM booked b WHERE b.legacy)
          ORDER BY o.id
       ) t) AS legacy_by_registration
"""


async def behandlingshistorik_decisions(
  session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str, from_at: datetime, to_at: datetime, fiscal_year: bool
) -> dict[str, list[JsonRow]]:
  """{rows, entries, operations, legacy_by_entry, legacy_by_registration}: the decisions registered in the window, in fiscal-year mode
  every one that booked one of the period's vouchers too, and what their receipts read."""
  if not await _caller_may_read(session, company_id):
    return {"rows": [], "entries": [], "operations": [], "legacy_by_entry": [], "legacy_by_registration": []}
  params = {"company_id": str(company_id), "period_id": str(fiscal_period_id), "from_at": from_at, "to_at": to_at, "fiscal_year": fiscal_year}
  found = (await session.execute(text(_DECISIONS), params)).mappings().one()
  return {key: json.loads(value) for key, value in found.items()}


class BehandlingshistorikRepository:
  """The report's other reads, of the company's rows."""

  def __init__(self, session: AsyncSession, company_id: UUID | str) -> None:
    self.session = session
    self.company_id = str(company_id)

  async def _rows(self, sql: str, **params: Any) -> list[JsonRow]:
    return await _json(self.session, f"SELECT coalesce(json_agg(t), '[]'::json)::text FROM ({sql}) t", {"c": self.company_id, **params})

  async def linked_entries(self, ids: Sequence[str]) -> dict[str, JsonRow]:
    """The verifikat skattekonto and bank rows were linked to or moved from: a link made this year may name last year's verifikat,
    which the period's entries do not hold. A deleted draft is missing."""
    rows = await self._rows(
      """SELECT id, voucher_series, voucher_number, source_type, source_id FROM journal_entries
         WHERE company_id = CAST(:c AS uuid) AND id::text = ANY (CAST(:ids AS text[]))""",
      ids=list(ids),
    )
    return {row["id"]: row for row in rows}

  async def migration_resets(self) -> list[JsonRow]:
    """The resets the company was archived or started by."""
    return await self._rows(
      """SELECT id, source_company_id, replacement_company_id, actor_id, reason, source_counts, created_at FROM company_migration_resets
         WHERE source_company_id = CAST(:c AS uuid) OR replacement_company_id = CAST(:c AS uuid) ORDER BY created_at"""
    )

  async def sie_imports(self) -> list[JsonRow]:
    rows = await self._rows(
      """SELECT id, user_id, filename, sie_type, fiscal_year_start, fiscal_year_end, accounts_count, transactions_count, status,
                error_message, imported_at, created_at, replaced_at, job_state, job_kind, job_phase, execution_actor_id,
                undo_actor_type, undo_actor_label, job_result, undone_at
         FROM sie_imports WHERE company_id = CAST(:c AS uuid) ORDER BY id"""
    )
    return [with_repair_outcome(row) for row in rows]

  async def bank_file_imports(self) -> list[JsonRow]:
    return await self._rows(
      """SELECT id, user_id, filename, file_format, transaction_count, imported_count, duplicate_count, status, error_message,
                date_from, date_to, created_at
         FROM bank_file_imports WHERE company_id = CAST(:c AS uuid) ORDER BY id"""
    )

  async def global_audit_rows(self, from_at: datetime, to_at: datetime) -> list[JsonRow]:
    """The audit rows of the company-less tables."""
    return await self._rows(
      """SELECT * FROM audit_log WHERE company_id IS NULL AND table_name = ANY (CAST(:tables AS text[]))
         AND created_at >= :from_at AND created_at <= :to_at ORDER BY created_at, id""",
      tables=list(GLOBAL_AUDITED_TABLES),
      from_at=from_at,
      to_at=to_at,
    )

  async def company_facts(self, from_at: datetime, to_at: datetime) -> list[JsonRow]:
    return await self._rows(
      """SELECT id, predicate, value_text, sys_from, sys_to, rank, deprecation_reason, supersedes_id, source_kind,
                approved_by_user_id, rationale
         FROM company_facts WHERE company_id = CAST(:c AS uuid) AND sys_from <= :to_at AND (sys_to IS NULL OR sys_to >= :from_at)
         ORDER BY sys_from""",
      from_at=from_at,
      to_at=to_at,
    )

  async def arkiv_activities(self) -> list[JsonRow]:
    return await self._rows(
      """SELECT a.id, a.schema_type, a.schema_version, a.model_ids, a.started_at, g.name AS agent_name, g.version AS agent_version
         FROM activities a LEFT JOIN agents g ON g.id = a.agent_id
         WHERE a.company_id = CAST(:c AS uuid) AND a.kind = 'extract' ORDER BY a.started_at"""
    )

  async def collection_cases(self) -> list[JsonRow]:
    return await self._rows(
      """SELECT cc.id, cc.submission_status, cc.opened_by, cc.opened_at, cc.closed_at, cc.close_reason, cc.provider_case_number,
                i.invoice_number
         FROM collection_cases cc LEFT JOIN invoices i ON i.id = cc.invoice_id
         WHERE cc.company_id = CAST(:c AS uuid) ORDER BY cc.id"""
    )

  async def collection_decisions(self, from_at: datetime, to_at: datetime) -> list[JsonRow]:
    return await self._rows(
      """SELECT id, case_id, occurred_at, label, actor_user_id, raw FROM collection_case_events
         WHERE company_id = CAST(:c AS uuid) AND kind = 'user_action' AND occurred_at >= :from_at AND occurred_at <= :to_at ORDER BY id""",
      from_at=from_at,
      to_at=to_at,
    )

  async def operation_sponsors(self, operation_ids: Sequence[str]) -> dict[str, str]:
    """The person each staged operation was staged for. Best-effort: a failed read leaves the proposal named by its agent alone."""
    try:
      async with self.session.begin_nested():
        rows = await self._rows(
          """SELECT id, user_id FROM pending_operations
             WHERE company_id = CAST(:c AS uuid) AND user_id IS NOT NULL AND id = ANY (CAST(:ids AS uuid[]))""",
          ids=list(operation_ids),
        )
    except DBAPIError:
      return {}
    return {row["id"]: row["user_id"] for row in rows}
