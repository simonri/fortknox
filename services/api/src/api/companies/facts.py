"""The company_facts write RPCs (record_company_fact, revert_company_fact; db_objects python_service), ported from SQL.

They run the RPCs' statements in the caller's transaction, as the plpgsql functions ran in the caller's. Arkiv's
fact store (src/lib/arkiv/facts/store.ts, arkiv module) calls them; until it lands they have no caller here.
"""

import json
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class CompanyFactNotFound(LookupError):
  """revert_company_fact's `fact % not found` (SQLSTATE no_data_found)."""

  def __init__(self, fact_id: UUID) -> None:
    super().__init__(f"fact {fact_id} not found")
    self.fact_id = fact_id


@dataclass(frozen=True, slots=True)
class FactAssertion:
  company_id: UUID
  subject_kind: str
  subject_id: UUID
  predicate: str
  value: Any
  value_text: str | None = None
  single_valued: bool = False
  valid_from: date | None = None
  valid_to: date | None = None
  source_kind: str | None = None
  source_document_id: UUID | None = None
  source_extraction_id: UUID | None = None
  evidence: dict[str, Any] | None = None
  confidence: Decimal | float | None = None
  rationale: str | None = None
  asserted_by_agent_id: UUID | None = None
  approved_by_user_id: UUID | None = None


def _jsonb(value: Any) -> str | None:
  return None if value is None else json.dumps(value)


async def record_company_fact(session: AsyncSession, fact: FactAssertion) -> UUID:
  """record_company_fact: an identical live reading only gains the new evidence (once per document page) and is
  returned; otherwise a single-valued reading closes the confirmed live rows whose validity overlaps (the first closed,
  by id, is the one superseded) and a new confirmed row is inserted."""
  p: dict[str, Any] = {
    "c": fact.company_id,
    "sk": fact.subject_kind,
    "sid": fact.subject_id,
    "pred": fact.predicate,
    "val": _jsonb(fact.value),
    "vf": fact.valid_from,
    "vt": fact.valid_to,
    "ev": _jsonb(fact.evidence),
  }
  same = (
    await session.execute(
      text("""
        SELECT id FROM company_facts
         WHERE company_id = :c AND subject_kind = :sk AND subject_id = :sid
           AND predicate = :pred AND value = CAST(:val AS jsonb)
           AND valid_from IS NOT DISTINCT FROM CAST(:vf AS date) AND valid_to IS NOT DISTINCT FROM CAST(:vt AS date)
           AND sys_to IS NULL AND rank <> 'deprecated'
         LIMIT 1
      """),
      p,
    )
  ).scalar_one_or_none()
  if same is not None:
    if fact.evidence is not None:
      await session.execute(
        text("""
          UPDATE company_facts SET sources = sources || jsonb_build_array(CAST(:ev AS jsonb))
           WHERE id = :id AND NOT EXISTS (
             SELECT 1 FROM company_facts f, jsonb_array_elements(f.sources) s
              WHERE f.id = :id
                AND s->>'document_id' IS NOT DISTINCT FROM CAST(:ev AS jsonb)->>'document_id'
                AND s->>'page' IS NOT DISTINCT FROM CAST(:ev AS jsonb)->>'page'
           )
        """),
        {"id": same, "ev": p["ev"]},
      )
    return same

  prev = None
  if fact.single_valued:
    prev = (
      await session.execute(
        text("""
          WITH closed AS (
            UPDATE company_facts SET sys_to = now()
             WHERE company_id = :c AND subject_kind = :sk AND subject_id = :sid
               AND predicate = :pred AND single_valued AND sys_to IS NULL AND rank <> 'deprecated' AND status = 'confirmed'
               AND daterange(valid_from, valid_to, '[]') && daterange(CAST(:vf AS date), CAST(:vt AS date), '[]')
            RETURNING id
          )
          SELECT id FROM closed ORDER BY id LIMIT 1
        """),
        p,
      )
    ).scalar_one_or_none()

  return (
    await session.execute(
      text("""
        INSERT INTO company_facts
          (company_id, subject_kind, subject_id, predicate, value, value_text, single_valued, valid_from, valid_to,
           supersedes_id, status, source_kind, source_document_id, source_extraction_id, sources, confidence, rationale,
           asserted_by_agent_id, approved_by_user_id)
        VALUES
          (:c, :sk, :sid, :pred, CAST(:val AS jsonb), :vt_text, :single, CAST(:vf AS date), CAST(:vt AS date),
           :prev, 'confirmed', :src_kind, :src_doc, :src_ext,
           CASE WHEN CAST(:ev AS jsonb) IS NULL THEN '[]'::jsonb ELSE jsonb_build_array(CAST(:ev AS jsonb)) END,
           coalesce(CAST(:conf AS numeric), 1), :rationale, :agent, :approver)
        RETURNING id
      """),
      {
        **p,
        "vt_text": fact.value_text,
        "single": fact.single_valued,
        "prev": prev,
        "src_kind": fact.source_kind,
        "src_doc": fact.source_document_id,
        "src_ext": fact.source_extraction_id,
        "conf": fact.confidence,
        "rationale": fact.rationale,
        "agent": fact.asserted_by_agent_id,
        "approver": fact.approved_by_user_id,
      },
    )
  ).scalar_one()


async def revert_company_fact(session: AsyncSession, fact_id: UUID, reason: str | None) -> UUID | None:
  """revert_company_fact: deprecate the fact (reason trimmed, 'reverted' when blank; sys_to closed if open) and, when
  it superseded a fact that is not deprecated, reinstate that one as a new row superseding the reverted fact. Returns
  the reinstated row's id, or None. A missing fact raises CompanyFactNotFound."""
  fact = (await session.execute(text("SELECT rank, supersedes_id FROM company_facts WHERE id = :id FOR UPDATE"), {"id": fact_id})).first()
  if fact is None:
    raise CompanyFactNotFound(fact_id)
  if fact.rank == "deprecated":
    return None
  await session.execute(
    text("""
      UPDATE company_facts
         SET rank = 'deprecated', deprecation_reason = coalesce(nullif(btrim(CAST(:r AS text)), ''), 'reverted'), sys_to = coalesce(sys_to, now())
       WHERE id = :id
    """),
    {"id": fact_id, "r": reason},
  )
  if fact.supersedes_id is None:
    return None
  prev = (await session.execute(text("SELECT rank FROM company_facts WHERE id = :id"), {"id": fact.supersedes_id})).first()
  if prev is None or prev.rank == "deprecated":
    return None
  return (
    await session.execute(
      text("""
        INSERT INTO company_facts
          (company_id, subject_kind, subject_id, predicate, value, value_text, single_valued, valid_from, valid_to,
           supersedes_id, status, source_kind, source_document_id, source_extraction_id, sources, confidence, rationale,
           asserted_by_agent_id, approved_by_user_id)
        SELECT company_id, subject_kind, subject_id, predicate, value, value_text, single_valued, valid_from, valid_to,
               :fact, status, source_kind, source_document_id, source_extraction_id, sources, confidence,
               'reinstated: ' || coalesce(nullif(btrim(CAST(:r AS text)), ''), 'reverted'), asserted_by_agent_id, approved_by_user_id
          FROM company_facts WHERE id = :prev
        RETURNING id
      """),
      {"fact": fact_id, "prev": fact.supersedes_id, "r": reason},
    )
  ).scalar_one()
