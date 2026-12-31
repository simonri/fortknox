"""The reads and writes of the Arkiv routes, search, history, crons and derivation (src/app/api/arkiv, src/lib/arkiv).

Accounted read through PostgREST, so each read was its own statement and a failed one answered `{ error }`: `fetch`
(api.documents.repository) keeps that, and the caller decides whether the failure is a 500 body or an exception. Ids a
person sent travel as text and are cast in the statement, so one that is not a uuid is the read's own error, as it was
PostgREST's. Dates come back as ISO strings (they are compared as such); id lists are bound arrays, so nothing here
slices them the way the TS had to for its GET urls. PostgREST's ilike reads `*` as `%`, and so do these.
"""

import json
from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.arkiv.predicates import PREDICATE_LABELS
from api.common.db_error import db_error
from api.common.js_error import database_error_fields
from api.documents.archive_folders import arkiv_document_page, arkiv_document_type_counts
from api.documents.read.types import NOT_STRUCTURED_MIME_SQL
from api.documents.repository import Fetched, fetch

_ID = "CAST(CAST(:id AS text) AS uuid)"

FACT_COLUMNS = """
  id, company_id, subject_kind, subject_id, predicate, value, value_text, single_valued, valid_from::text, valid_to::text, sys_from, sys_to, rank,
  deprecation_reason, supersedes_id, status, source_kind, source_document_id, source_extraction_id, sources, confidence, rationale,
  approved_by_user_id, created_at
"""
"""FactRow (src/lib/arkiv/facts/store.ts)."""

_CONFIDENCE = "CAST(CAST(confidence AS text) AS double precision) AS confidence"
"""document_classifications.confidence is a real, which asyncpg reads as the nearest double (0.4 as 0.4000000059604645); PostgREST
answered its shortest decimal."""


def ilike_pattern(query: str) -> str:
  """likePattern: the person's words as an ILIKE pattern, the wildcards in them plain spaces."""
  return f"%{query.replace('%', ' ').replace('_', ' ')}%".replace("*", "%")


async def _by_ids(session: AsyncSession, sql: str, ids: Sequence[Any], **params: Any) -> Fetched:
  """`sql` over the distinct `ids` (bound as :ids); no ids, no read."""
  distinct = list(dict.fromkeys(str(i) for i in ids))
  if not distinct:
    return Fetched(rows=[])
  return await fetch(session, sql, {"ids": distinct, **params})


# ── parties ─────────────────────────────────────────────────────────────────────────────────────────────────────


async def _party_ids(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[str]:
  fetched = await fetch(session, sql, params)
  if fetched.error is not None:
    raise db_error(fetched.error, "party lookup failed")
  return [str(r["id"]) for r in fetched.rows]


async def party_by_org_number(session: AsyncSession, company_id: UUID | str, org_number: str) -> str | None:
  """The live party that carries the number; parties_company_org_number_live allows one."""
  ids = await _party_ids(
    session, "SELECT id FROM parties WHERE company_id = :c AND org_number = :o AND merged_into IS NULL", {"c": str(company_id), "o": org_number}
  )
  return ids[0] if ids else None


async def parties_by_name(session: AsyncSession, company_id: UUID | str, key: str, name: str) -> list[str]:
  """Live parties that carry the name as an alias key, or print it as their display or legal name; at most five each."""
  ids: list[str] = []
  for condition, value in (
    ("alias_keys @> CAST(:v AS text[])", [key]),
    ("display_name ILIKE :v", name.replace("*", "%")),
    ("legal_name ILIKE :v", name.replace("*", "%")),
  ):
    ids += await _party_ids(
      session,
      f"SELECT id FROM parties WHERE company_id = :c AND merged_into IS NULL AND archived_at IS NULL AND {condition} LIMIT 5",
      {"c": str(company_id), "v": value},
    )
  return list(dict.fromkeys(ids))


async def party_names(session: AsyncSession, ids: Sequence[Any]) -> Fetched:
  return await _by_ids(session, "SELECT id, display_name FROM parties WHERE id = ANY(CAST(:ids AS uuid[]))", ids)


# ── agreements ──────────────────────────────────────────────────────────────────────────────────────────────────

# The archive's agreements are the ones read from its documents; the ones a person registers by hand live in Avtal och
# åtaganden (api.corporate.commitments).
_AGREEMENT_COLUMNS = """
  id, kind, title, status, counterparty_party_id, counterparty_name, amount, currency, period, starts_on::text, ends_on::text, source_document_id, sources
"""


async def document_agreements(session: AsyncSession, company_id: UUID) -> Fetched:
  return await fetch(
    session,
    f"""
      SELECT {_AGREEMENT_COLUMNS} FROM agreements
      WHERE company_id = :c AND source_document_id IS NOT NULL
      ORDER BY agreements.status ASC, agreements.ends_on ASC NULLS LAST
      LIMIT 500
    """,
    {"c": company_id},
  )


async def document_agreement(session: AsyncSession, company_id: UUID, agreement_id: str) -> Fetched:
  return await fetch(
    session,
    f"SELECT {_AGREEMENT_COLUMNS} FROM agreements WHERE id = {_ID} AND company_id = :c AND source_document_id IS NOT NULL",
    {"id": agreement_id, "c": company_id},
  )


async def live_obligations(session: AsyncSession, agreement_ids: Sequence[Any]) -> Fetched:
  """Every payment of the agreements that nobody waived, in due order."""
  return await _by_ids(
    session,
    """
      SELECT agreement_id, due_on::text, amount, currency, status, kind FROM agreement_obligations
      WHERE agreement_id = ANY(CAST(:ids AS uuid[])) AND status <> 'waived'
      ORDER BY agreement_obligations.due_on ASC, id ASC
    """,
    agreement_ids,
  )


async def obligations_since(session: AsyncSession, agreement_id: str, since: str) -> Fetched:
  return await fetch(
    session,
    f"""
      SELECT id, kind, due_on::text, amount, currency, amount_is_estimate, status, direction, transaction_id FROM agreement_obligations
      WHERE agreement_id = {_ID} AND due_on >= CAST(CAST(:since AS text) AS date)
      ORDER BY agreement_obligations.due_on ASC LIMIT 60
    """,
    {"id": agreement_id, "since": since},
  )


async def expected_payment_counts(session: AsyncSession, agreement_ids: Sequence[Any]) -> Fetched:
  return await _by_ids(
    session,
    """
      SELECT agreement_id, count(*) AS n FROM agreement_obligations
      WHERE agreement_id = ANY(CAST(:ids AS uuid[])) AND status = 'expected' GROUP BY agreement_id
    """,
    agreement_ids,
  )


async def agreement_deadlines(session: AsyncSession, company_id: UUID, agreement_id: str | None = None) -> Fetched:
  """The open rows in Viktiga datum the agreements (or one agreement) put there."""
  return await fetch(
    session,
    """
      SELECT id, title, due_date::text, status, source_key FROM deadlines
      WHERE company_id = :c AND source_key LIKE :key AND is_completed = false AND dismissed_at IS NULL
      ORDER BY deadlines.due_date ASC
    """,
    {"c": company_id, "key": f"agreement:{agreement_id}:%" if agreement_id else "agreement:%"},
  )


async def open_duplicate_findings(session: AsyncSession, company_id: UUID) -> Fetched:
  return await fetch(
    session, "SELECT detail FROM arkiv_findings WHERE company_id = :c AND kind = 'agreement_duplicate' AND status = 'open' LIMIT 200", {"c": company_id}
  )


async def agreement_links(session: AsyncSession, agreement_id: str) -> Fetched:
  return await fetch(
    session, f"SELECT document_id, basis, method FROM document_links WHERE agreement_id = {_ID} AND retired_at IS NULL LIMIT 50", {"id": agreement_id}
  )


async def linked_assets(session: AsyncSession, document_ids: Sequence[Any]) -> Fetched:
  return await _by_ids(
    session,
    """
      SELECT asset_id FROM document_links
      WHERE document_id = ANY(CAST(:ids AS uuid[])) AND target_kind = 'asset' AND retired_at IS NULL LIMIT 20
    """,
    document_ids,
  )


async def asset_names(session: AsyncSession, ids: Sequence[Any]) -> Fetched:
  return await _by_ids(session, "SELECT id, name FROM assets WHERE id = ANY(CAST(:ids AS uuid[]))", ids)


async def agreements_from_documents(session: AsyncSession, document_ids: Sequence[Any]) -> Fetched:
  return await _by_ids(
    session,
    "SELECT id, source_document_id, title, counterparty_name, amount, currency, period FROM agreements WHERE source_document_id = ANY(CAST(:ids AS uuid[]))",
    document_ids,
  )


async def derived_agreements(session: AsyncSession) -> Fetched:
  """Every company's agreements read from a document, the oldest derivation first (the daily cron)."""
  return await fetch(
    session, "SELECT company_id, source_document_id, derived_at FROM agreements WHERE source_document_id IS NOT NULL ORDER BY derived_at ASC, id ASC"
  )


async def active_manual_agreement_companies(session: AsyncSession) -> Fetched:
  return await fetch(session, "SELECT company_id FROM agreements WHERE origin = 'manual' AND status = 'active' ORDER BY id ASC")


# What a document's record derives (api.arkiv.agreements.store) and the bank's answer to it (.observe). An amount leaves the
# drafts as a Decimal and a date as an ISO string.


async def document_to_derive(session: AsyncSession, document_id: UUID | str) -> Fetched:
  return await fetch(
    session, f"SELECT id, company_id, user_id, file_name, admission_state FROM document_attachments WHERE id = {_ID}", {"id": str(document_id)}
  )


async def agreement_of_document(session: AsyncSession, document_id: UUID | str) -> Fetched:
  return await fetch(session, f"SELECT id, company_id, kind FROM agreements WHERE source_document_id = {_ID}", {"id": str(document_id)})


async def upsert_derived_agreement(session: AsyncSession, row: Mapping[str, Any]) -> Fetched:
  """The document's agreement (one per document), inserted or brought to `row`."""
  casts = {"starts_on": "CAST(CAST(:starts_on AS text) AS date)", "ends_on": "CAST(CAST(:ends_on AS text) AS date)", "sources": "CAST(:sources AS jsonb)"}
  return await fetch(
    session,
    f"""
      INSERT INTO agreements ({", ".join(row)}) VALUES ({", ".join(casts.get(c, f":{c}") for c in row)})
      ON CONFLICT (source_document_id) DO UPDATE SET {", ".join(f"{c} = EXCLUDED.{c}" for c in row)}
      RETURNING id
    """,
    {**row, "sources": json.dumps(row["sources"])},
  )


async def delete_agreement(session: AsyncSession, company_id: UUID, agreement_id: str) -> Fetched:
  return await fetch(session, f"DELETE FROM agreements WHERE id = {_ID} AND company_id = :c", {"id": agreement_id, "c": company_id})


async def retire_other_party_links(session: AsyncSession, document_id: UUID, party_id: str) -> Fetched:
  """The document's live party links to anyone but `party_id`, except the ones a person made."""
  return await fetch(
    session,
    f"""
      UPDATE document_links SET retired_at = now(), retired_reason = 'counterparty changed on re-derivation'
      WHERE document_id = :d AND target_kind = 'party' AND party_id <> {_ID} AND method <> 'person' AND retired_at IS NULL
    """,
    {"d": document_id, "id": party_id},
  )


async def live_link(session: AsyncSession, document_id: UUID, target_kind: str, target_id: str) -> Fetched:
  return await fetch(
    session,
    f"SELECT id FROM document_links WHERE document_id = :d AND target_kind = :kind AND target_id = {_ID} AND retired_at IS NULL",
    {"d": document_id, "kind": target_kind, "id": target_id},
  )


async def insert_link(session: AsyncSession, link: Mapping[str, Any]) -> Fetched:
  column = {"party": "party_id", "agreement": "agreement_id"}[link["target_kind"]]
  return await fetch(
    session,
    f"""
      INSERT INTO document_links (company_id, document_id, target_kind, {column}, basis, method, confidence, evidence, activity_id)
      VALUES (:company_id, :document_id, :target_kind, :target_id, :basis, :method, :confidence, CAST(:evidence AS jsonb), :activity_id)
    """,
    {**link, "evidence": json.dumps(link["evidence"])},
  )


async def agreement_obligations(session: AsyncSession, agreement_id: str) -> Fetched:
  return await fetch(
    session,
    f"SELECT id, kind, due_on::text, amount, amount_is_estimate, status FROM agreement_obligations WHERE agreement_id = {_ID}",
    {"id": agreement_id},
  )


async def insert_obligations(session: AsyncSession, company_id: UUID, agreement_id: str, drafts: Sequence[Mapping[str, Any]]) -> Fetched:
  """The drafts (ObligationDraft as dicts) as expected payments, all or none."""
  rows = [{**draft, "amount": str(draft["amount"]), "evidence": {"fields": draft["fields"]}} for draft in drafts]
  return await fetch(
    session,
    f"""
      INSERT INTO agreement_obligations (company_id, agreement_id, kind, due_on, amount, currency, amount_is_estimate, direction, evidence)
      SELECT :c, {_ID}, d.kind, d.due_on, d.amount, d.currency, d.estimate, d.direction, d.evidence
      FROM jsonb_to_recordset(CAST(:rows AS jsonb))
        AS d(kind text, due_on date, amount numeric, currency text, estimate boolean, direction text, evidence jsonb)
    """,
    {"c": company_id, "id": agreement_id, "rows": json.dumps(rows)},
  )


async def update_obligation_draft(session: AsyncSession, obligation_id: UUID, draft: Mapping[str, Any]) -> Fetched:
  return await fetch(
    session,
    "UPDATE agreement_obligations SET amount = :amount, amount_is_estimate = :estimate, evidence = CAST(:evidence AS jsonb) WHERE id = :id",
    {"id": obligation_id, "amount": draft["amount"], "estimate": draft["estimate"], "evidence": json.dumps({"fields": draft["fields"]})},
  )


async def delete_obligation(session: AsyncSession, obligation_id: UUID) -> Fetched:
  return await fetch(session, "DELETE FROM agreement_obligations WHERE id = :id", {"id": obligation_id})


async def source_key_deadlines(session: AsyncSession, company_id: UUID, prefix: str) -> Fetched:
  return await fetch(
    session,
    """
      SELECT id, source_key, title, due_date::text, is_completed, dismissed_at, status FROM deadlines
      WHERE company_id = :c AND source_key LIKE :prefix
    """,
    {"c": company_id, "prefix": f"{prefix}%"},
  )


async def insert_agreement_deadline(
  session: AsyncSession, company_id: UUID, values: Mapping[str, Any], *, source_key: str, document_id: UUID | str | None
) -> Fetched:
  """values: {title, due_date, priority, notes, status, status_changed_at}."""
  return await fetch(
    session,
    """
      INSERT INTO deadlines (
        company_id, user_id, title, due_date, deadline_type, priority, is_completed, source, status, status_changed_at, notes,
        is_auto_generated, reminder_offsets, source_document_id, source_key
      ) VALUES (
        :c, NULL, :title, CAST(CAST(:due_date AS text) AS date), 'other', :priority, false, 'system', :status, :status_changed_at, :notes,
        true, '{14,7,1,0}', CAST(CAST(:document_id AS text) AS uuid), :source_key
      )
    """,
    {"c": company_id, **values, "source_key": source_key, "document_id": str(document_id) if document_id else None},
  )


async def update_deadline(session: AsyncSession, deadline_id: UUID, values: Mapping[str, Any]) -> Fetched:
  """values: {title, due_date, priority, notes} and, for a recomputed status, {status, status_changed_at}."""
  columns = ", ".join(f"{c} = {'CAST(CAST(:due_date AS text) AS date)' if c == 'due_date' else f':{c}'}" for c in values)
  return await fetch(session, f"UPDATE deadlines SET {columns} WHERE id = :id", {"id": deadline_id, **values})


async def delete_deadline(session: AsyncSession, deadline_id: UUID) -> Fetched:
  return await fetch(session, "DELETE FROM deadlines WHERE id = :id", {"id": deadline_id})


async def delete_source_key_deadlines(session: AsyncSession, company_id: UUID, prefix: str) -> Fetched:
  """Every deadline under the key prefix, completed and dismissed ones too; answers their ids."""
  return await fetch(session, "DELETE FROM deadlines WHERE company_id = :c AND source_key LIKE :prefix RETURNING id", {"c": company_id, "prefix": f"{prefix}%"})


async def obligations_to_observe(session: AsyncSession, company_id: UUID | str, from_: str, to: str, agreement_ids: Sequence[str] | None) -> Fetched:
  """The payments that may still arrive, due inside [from_, to], in due order; of `agreement_ids` only when given."""
  return await fetch(
    session,
    """
      SELECT id, agreement_id, due_on::text, amount, currency, amount_is_estimate, status, direction FROM agreement_obligations
      WHERE company_id = :c AND status IN ('expected', 'missed')
        AND due_on BETWEEN CAST(CAST(:from_ AS text) AS date) AND CAST(CAST(:to AS text) AS date)
        AND (CAST(:ids AS uuid[]) IS NULL OR agreement_id = ANY(CAST(:ids AS uuid[])))
      ORDER BY agreement_obligations.due_on ASC, id ASC
    """,
    {"c": str(company_id), "from_": from_, "to": to, "ids": None if agreement_ids is None else [str(i) for i in agreement_ids]},
  )


async def agreement_counterparties(session: AsyncSession, agreement_ids: Sequence[Any]) -> Fetched:
  return await _by_ids(session, "SELECT id, counterparty_party_id, counterparty_name FROM agreements WHERE id = ANY(CAST(:ids AS uuid[]))", agreement_ids)


async def party_identities(session: AsyncSession, ids: Sequence[Any]) -> Fetched:
  return await _by_ids(session, "SELECT id, display_name, legal_name, alias_keys FROM parties WHERE id = ANY(CAST(:ids AS uuid[]))", ids)


async def transactions_between(session: AsyncSession, company_id: UUID | str, from_: str, to: str) -> Fetched:
  """The company's bank rows of the days nobody ignored."""
  return await fetch(
    session,
    """
      SELECT id, date::text, amount, currency, description, original_description, merchant_name FROM transactions
      WHERE company_id = :c AND is_ignored = false
        AND date BETWEEN CAST(CAST(:from_ AS text) AS date) AND CAST(CAST(:to AS text) AS date)
      ORDER BY id ASC
    """,
    {"c": str(company_id), "from_": from_, "to": to},
  )


async def match_obligation(session: AsyncSession, obligation_id: UUID, transaction_id: UUID, basis: str) -> Fetched:
  return await fetch(
    session,
    "UPDATE agreement_obligations SET status = 'matched', transaction_id = :t, matched_basis = :basis, matched_at = now() WHERE id = :id",
    {"id": obligation_id, "t": transaction_id, "basis": basis},
  )


async def miss_obligation(session: AsyncSession, obligation_id: UUID) -> Fetched:
  return await fetch(session, "UPDATE agreement_obligations SET status = 'missed' WHERE id = :id", {"id": obligation_id})


async def every_company(session: AsyncSession, limit: int) -> list[str]:
  fetched = await fetch(session, "SELECT id FROM companies LIMIT :n", {"n": limit})
  if fetched.error is not None:
    raise db_error(fetched.error, "companies fetch failed")
  return [str(r["id"]) for r in fetched.rows]


# ── facts and findings ──────────────────────────────────────────────────────────────────────────────────────────


async def agreement_facts(session: AsyncSession, company_id: UUID, agreement_id: str) -> Fetched:
  return await fetch(
    session,
    f"""
      SELECT {FACT_COLUMNS} FROM company_facts
      WHERE company_id = :c AND subject_kind = 'agreement' AND subject_id = {_ID} ORDER BY sys_from DESC LIMIT 300
    """,
    {"c": company_id, "id": agreement_id},
  )


async def subject_facts(session: AsyncSession, company_id: UUID, subject_kind: str, subject_id: str) -> Fetched:
  return await fetch(
    session,
    f"""
      SELECT {FACT_COLUMNS} FROM company_facts
      WHERE company_id = :c AND subject_kind = :kind AND subject_id = {_ID} ORDER BY predicate ASC, sys_from DESC LIMIT 1000
    """,
    {"c": company_id, "kind": subject_kind, "id": subject_id},
  )


async def document_facts(session: AsyncSession, company_id: UUID, document_id: str) -> Fetched:
  return await fetch(
    session,
    f"""
      SELECT {FACT_COLUMNS} FROM company_facts
      WHERE company_id = :c AND source_document_id = {_ID} AND rank <> 'deprecated' ORDER BY sys_from DESC LIMIT 200
    """,
    {"c": company_id, "id": document_id},
  )


async def live_facts(session: AsyncSession, company_id: UUID | str, subject_kind: str, subject_id: str, as_of: str | None) -> Fetched:
  """The subject's facts believed now, not deprecated and confirmed; valid on `as_of` when given."""
  return await fetch(
    session,
    f"""
      SELECT {FACT_COLUMNS} FROM company_facts
      WHERE company_id = :c AND subject_kind = :kind AND subject_id = {_ID} AND sys_to IS NULL AND rank <> 'deprecated' AND status = 'confirmed'
        AND (CAST(:as_of AS text) IS NULL OR (
          (valid_from IS NULL OR valid_from <= CAST(CAST(:as_of AS text) AS date)) AND (valid_to IS NULL OR valid_to >= CAST(CAST(:as_of AS text) AS date))
        ))
      ORDER BY predicate ASC
    """,
    {"c": str(company_id), "kind": subject_kind, "id": subject_id, "as_of": as_of},
  )


async def fact_rank(session: AsyncSession, company_id: UUID, fact_id: str) -> Fetched:
  return await fetch(session, f"SELECT id, rank FROM company_facts WHERE id = {_ID} AND company_id = :c", {"id": fact_id, "c": company_id})


async def open_findings(session: AsyncSession, company_id: UUID) -> Fetched:
  return await fetch(
    session,
    """
      SELECT id AS finding_id, kind, key, severity, subject_kind, subject_id, detail, first_seen_at, last_seen_at FROM arkiv_findings
      WHERE company_id = :c AND status = 'open' ORDER BY severity DESC, first_seen_at DESC LIMIT 200
    """,
    {"c": company_id},
  )


async def close_finding(session: AsyncSession, company_id: UUID, finding_id: str, *, status: str, resolution: str, note: str | None, user_id: UUID) -> Fetched:
  return await fetch(
    session,
    f"""
      UPDATE arkiv_findings
      SET status = :status, resolution = :resolution, resolution_note = :note, resolved_at = clock_timestamp(), resolved_by_user_id = :u
      WHERE id = {_ID} AND company_id = :c AND status = 'open'
      RETURNING id, kind, detail
    """,
    {"id": finding_id, "c": company_id, "status": status, "resolution": resolution, "note": note, "u": user_id},
  )


# ── documents ───────────────────────────────────────────────────────────────────────────────────────────────────


async def folder_counts(session: AsyncSession, company_id: UUID, year: int | None) -> Fetched:
  return await _rpc(session, arkiv_document_type_counts(session, company_id, year))


async def folder_page(session: AsyncSession, company_id: UUID, mode: str, types: list[str] | None, year: int | None, offset: int, limit: int) -> Fetched:
  return await _rpc(session, arkiv_document_page(session, company_id, mode, types, year, offset, limit))


async def _rpc(session: AsyncSession, call: Any) -> Fetched:
  """An RPC's rows, or the error it raised, as supabase.rpc answered it."""
  try:
    async with session.begin_nested():
      return Fetched(rows=await call)
  except Exception as err:
    fields = database_error_fields(err)
    if fields is None:
      raise
    return Fetched(rows=[], error=fields)


async def documents_named(session: AsyncSession, company_id: UUID, query: str, limit: int) -> Fetched:
  return await fetch(
    session,
    "SELECT id FROM document_attachments WHERE company_id = :c AND file_name ILIKE :like LIMIT :n",
    {"c": company_id, "like": ilike_pattern(query), "n": limit},
  )


async def archive_documents(session: AsyncSession, company_id: UUID, ids: Sequence[str] | None, limit: int) -> Fetched:
  """The archive's documents (admitted or held, no structured payloads), newest first; only `ids` when given."""
  return await fetch(
    session,
    f"""
      SELECT id, created_at, file_name, mime_type, file_size_bytes, doc_type, admission_state, journal_entry_id, journal_entry_line_id, extracted_data,
             page_count
      FROM document_attachments
      WHERE company_id = :c AND admission_state IN ('admitted', 'held') AND {NOT_STRUCTURED_MIME_SQL}
        AND (CAST(:ids AS uuid[]) IS NULL OR id = ANY(CAST(:ids AS uuid[])))
      ORDER BY created_at DESC LIMIT :n
    """,
    {"c": company_id, "ids": None if ids is None else list(ids), "n": limit},
  )


async def file_names(session: AsyncSession, ids: Sequence[Any]) -> Fetched:
  return await _by_ids(session, "SELECT id, file_name, journal_entry_id FROM document_attachments WHERE id = ANY(CAST(:ids AS uuid[]))", ids)


async def current_payloads(session: AsyncSession, document_ids: Sequence[Any]) -> Fetched:
  return await _by_ids(
    session, "SELECT document_id, payload FROM document_extractions WHERE document_id = ANY(CAST(:ids AS uuid[])) AND is_current = true", document_ids
  )


async def entry_vouchers(session: AsyncSession, entry_ids: Sequence[Any]) -> Fetched:
  return await _by_ids(
    session, "SELECT id, voucher_series, voucher_number, entry_date::text FROM journal_entries WHERE id = ANY(CAST(:ids AS uuid[]))", entry_ids
  )


async def document_record(session: AsyncSession, company_id: UUID, document_id: str) -> Fetched:
  return await fetch(
    session,
    f"""
      SELECT id, file_name, created_at, page_count, doc_type, admission_state, journal_entry_id, journal_entry_line_id, pages_read_at, read_error,
             extracted_data, mime_type
      FROM document_attachments WHERE id = {_ID} AND company_id = :c
    """,
    {"id": document_id, "c": company_id},
  )


async def current_classification(session: AsyncSession, document_id: str) -> Fetched:
  return await fetch(
    session,
    f"""
      SELECT summary, {_CONFIDENCE}, decided_by, signals, suggested_type, doc_type FROM document_classifications
      WHERE document_id = {_ID} AND is_current = true
    """,
    {"id": document_id},
  )


async def current_extraction(session: AsyncSession, document_id: str) -> Fetched:
  return await fetch(
    session,
    f"SELECT id, schema_type, pass, payload, review_fields FROM document_extractions WHERE document_id = {_ID} AND is_current = true",
    {"id": document_id},
  )


async def document_links(session: AsyncSession, document_id: str) -> Fetched:
  return await fetch(
    session,
    f"""
      SELECT id, target_kind, target_id, party_id, agreement_id, asset_id, basis, method FROM document_links
      WHERE document_id = {_ID} AND retired_at IS NULL
    """,
    {"id": document_id},
  )


# ── review ──────────────────────────────────────────────────────────────────────────────────────────────────────

_REVIEW_COLUMNS = "id, file_name, created_at, page_count, doc_type"


async def held_documents(session: AsyncSession, company_id: UUID) -> Fetched:
  return await fetch(
    session,
    f"SELECT {_REVIEW_COLUMNS} FROM document_attachments WHERE company_id = :c AND admission_state = 'held' ORDER BY created_at DESC LIMIT 100",
    {"c": company_id},
  )


async def unsure_classifications(session: AsyncSession, company_id: UUID) -> Fetched:
  return await fetch(
    session,
    f"""
      SELECT document_id, doc_type, {_CONFIDENCE}, relevance, relevance_reason, addressed_to, summary, suggested_type FROM document_classifications
      WHERE company_id = :c AND is_current = true AND decided_by = 'model'
        AND (relevance <> 'relevant' OR doc_type = 'other' OR document_classifications.confidence < 0.6)
      LIMIT 200
    """,
    {"c": company_id},
  )


async def loose_documents_since(session: AsyncSession, company_id: UUID, ids: Sequence[Any], since: str) -> Fetched:
  """Of `ids`, the admitted documents on no verifikat that arrived since `since`, newest first."""
  return await _by_ids(
    session,
    f"""
      SELECT {_REVIEW_COLUMNS} FROM document_attachments
      WHERE company_id = :c AND admission_state = 'admitted' AND id = ANY(CAST(:ids AS uuid[])) AND journal_entry_id IS NULL
        AND journal_entry_line_id IS NULL AND created_at >= CAST(CAST(:since AS text) AS timestamptz)
      ORDER BY created_at DESC
    """,
    ids,
    c=company_id,
    since=since,
  )


async def extractions_to_confirm(session: AsyncSession, company_id: UUID) -> Fetched:
  return await fetch(
    session,
    """
      SELECT document_id, schema_type, review_fields, payload, validation FROM document_extractions
      WHERE company_id = :c AND is_current = true AND review_fields <> '{}' LIMIT 200
    """,
    {"c": company_id},
  )


async def review_documents(session: AsyncSession, company_id: UUID, ids: Sequence[Any]) -> Fetched:
  return await _by_ids(
    session,
    f"SELECT {_REVIEW_COLUMNS} FROM document_attachments WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[])) ORDER BY created_at DESC",
    ids,
    c=company_id,
  )


# ── search ──────────────────────────────────────────────────────────────────────────────────────────────────────


async def search_file_names(session: AsyncSession, company_id: UUID | str, query: str, limit: int) -> Fetched:
  return await fetch(
    session,
    f"""
      SELECT id, file_name FROM document_attachments
      WHERE company_id = :c AND admission_state IN ('admitted', 'held') AND {NOT_STRUCTURED_MIME_SQL} AND file_name ILIKE :like
      ORDER BY created_at DESC LIMIT :n
    """,
    {"c": str(company_id), "like": ilike_pattern(query), "n": limit},
  )


async def search_agreements(session: AsyncSession, company_id: UUID | str, query: str, limit: int) -> Fetched:
  return await fetch(
    session,
    """
      SELECT id, title, counterparty_name, kind, ends_on::text FROM agreements
      WHERE company_id = :c AND source_document_id IS NOT NULL AND (title ILIKE :like OR counterparty_name ILIKE :like) LIMIT :n
    """,
    {"c": str(company_id), "like": ilike_pattern(query), "n": limit},
  )


async def search_facts(session: AsyncSession, company_id: UUID | str, query: str, limit: int) -> Fetched:
  # "momsperiod" is the Swedish label of vat_period: a query that names a predicate the way people do finds its facts.
  labelled = [predicate for predicate, label in PREDICATE_LABELS.items() if query.lower() in label.lower()]
  return await fetch(
    session,
    """
      SELECT id, predicate, value_text, subject_kind, subject_id, source_document_id FROM company_facts
      WHERE company_id = :c AND sys_to IS NULL AND rank <> 'deprecated'
        AND (value_text ILIKE :like OR predicate ILIKE :like OR predicate = ANY(CAST(:labelled AS text[]))) LIMIT :n
    """,
    {"c": str(company_id), "like": ilike_pattern(query), "labelled": labelled, "n": limit},
  )


async def titled_documents(session: AsyncSession, company_id: UUID, ids: Sequence[Any]) -> Fetched:
  return await _by_ids(
    session, "SELECT id, file_name, doc_type FROM document_attachments WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[]))", ids, c=company_id
  )


# ── history ─────────────────────────────────────────────────────────────────────────────────────────────────────


async def _history(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  fetched = await fetch(session, sql, params)
  if fetched.error is not None:
    raise RuntimeError(f"history read failed: {fetched.error['message']}")
  return fetched.rows


async def document_audit_rows(session: AsyncSession, company_id: UUID | str, limit: int) -> list[dict[str, Any]]:
  return await _history(
    session,
    """
      SELECT id, action, record_id, user_id, actor_type, actor_label, old_state, new_state, created_at FROM audit_log
      WHERE company_id = :c AND table_name = 'document_attachments' ORDER BY created_at DESC LIMIT :n
    """,
    {"c": str(company_id), "n": limit},
  )


async def processing_rows(session: AsyncSession, company_id: UUID | str, event_types: Sequence[str], limit: int) -> list[dict[str, Any]]:
  return await _history(
    session,
    """
      SELECT event_id, event_type, aggregate_id, payload, actor, occurred_at FROM processing_history
      WHERE company_id = :c AND event_type = ANY(CAST(:types AS text[])) ORDER BY occurred_at DESC LIMIT :n
    """,
    {"c": str(company_id), "types": list(event_types), "n": limit},
  )


async def activity_rows(session: AsyncSession, company_id: UUID | str, limit: int) -> list[dict[str, Any]]:
  return await _history(
    session,
    "SELECT id, document_id, kind, started_at FROM activities WHERE company_id = :c ORDER BY started_at DESC LIMIT :n",
    {"c": str(company_id), "n": limit},
  )


async def classification_rows(session: AsyncSession, company_id: UUID | str, limit: int) -> list[dict[str, Any]]:
  return await _history(
    session,
    "SELECT id, document_id, doc_type, decided_by, created_at FROM document_classifications WHERE company_id = :c ORDER BY created_at DESC LIMIT :n",
    {"c": str(company_id), "n": limit},
  )


async def history_documents(session: AsyncSession, ids: Sequence[str]) -> list[dict[str, Any]]:
  if not ids:
    return []
  return await _history(session, "SELECT id, file_name, mime_type FROM document_attachments WHERE id = ANY(CAST(:ids AS uuid[]))", {"ids": list(ids)[:1000]})


# ── the graph and the meter ─────────────────────────────────────────────────────────────────────────────────────


async def mark_graph_stale(session: AsyncSession, company_id: UUID | str) -> Fetched:
  return await fetch(session, "UPDATE arkiv_graph_snapshots SET stale = true WHERE company_id = :c", {"c": str(company_id)})


async def add_usage(session: AsyncSession, company_id: UUID | str, activity: str, units: int, day: str) -> Fetched:
  """arkiv_usage_add (db_objects python_service): the day's count of the activity grows by `units`."""
  return await fetch(
    session,
    """
      INSERT INTO arkiv_usage_daily (company_id, day, activity, units)
      VALUES (:c, CAST(CAST(:day AS text) AS date), :activity, GREATEST(CAST(:units AS integer), 0))
      ON CONFLICT (company_id, day, activity) DO UPDATE SET units = arkiv_usage_daily.units + EXCLUDED.units, updated_at = now()
    """,
    {"c": str(company_id), "day": day, "activity": activity, "units": units},
  )


# ── ask ─────────────────────────────────────────────────────────────────────────────────────────────────────────


async def document_to_ask(session: AsyncSession, company_id: UUID | str, document_id: str) -> Fetched:
  return await fetch(
    session, f"SELECT id, file_name, page_count FROM document_attachments WHERE id = {_ID} AND company_id = :c", {"id": document_id, "c": str(company_id)}
  )


async def page_texts(session: AsyncSession, document_id: str) -> Fetched:
  return await fetch(session, f"SELECT page_no, text, words FROM document_pages WHERE document_id = {_ID} ORDER BY page_no ASC", {"id": document_id})
