"""Facts in and out of company_facts (port of src/lib/arkiv/facts/store.ts). Writes go through record_company_fact and
revert_company_fact (api.companies.facts), so supersession is atomic and the guard trigger keeps history intact."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.arkiv import repository
from api.arkiv.facts.derive import derive_facts
from api.arkiv.numbers import json_ready, now_iso
from api.arkiv.predicates import FactSubjectKind, has_fact_predicates
from api.common.db_error import db_error
from api.common.js_error import database_error_fields, error_message, js_slice, js_str
from api.companies.facts import FactAssertion, record_company_fact, revert_company_fact
from api.documents.repository import Fetched

type FactSourceKind = Literal["extraction", "ledger", "registry", "person", "agent"]


@dataclass(frozen=True, slots=True, kw_only=True)
class RecordFactInput:
  company_id: UUID | str
  subject_kind: FactSubjectKind
  subject_id: UUID | str
  predicate: str
  value: Any
  """Stored as jsonb: a scalar for most predicates, a small object for a baseline or a counterparty."""
  value_text: str | None = None
  """The value as text; `String(value)` when left out."""
  single_valued: bool = True
  valid_from: str | None = None
  valid_to: str | None = None
  source_kind: FactSourceKind
  source_document_id: UUID | str | None = None
  source_extraction_id: UUID | str | None = None
  evidence: Mapping[str, Any] | None = None
  confidence: float = 1
  rationale: str | None = None
  asserted_by_agent_id: UUID | str | None = None
  approved_by_user_id: UUID | str | None = None


def _uuid(value: UUID | str | None) -> UUID | None:
  return None if value is None else UUID(str(value))


def _date(value: str | None) -> date | None:
  return None if value is None else date.fromisoformat(value)


def _message(err: BaseException) -> str:
  fields = database_error_fields(err)
  return fields["message"] if fields else error_message(err)


async def record_fact(session: AsyncSession, fact: RecordFactInput) -> UUID:
  """Records one fact through record_company_fact and returns the id that now carries the value."""
  try:
    assertion = FactAssertion(
      company_id=UUID(str(fact.company_id)),
      subject_kind=fact.subject_kind,
      subject_id=UUID(str(fact.subject_id)),
      predicate=fact.predicate,
      value=json_ready(fact.value),
      value_text=js_str(fact.value) if fact.value_text is None else fact.value_text,
      single_valued=fact.single_valued,
      valid_from=_date(fact.valid_from),
      valid_to=_date(fact.valid_to),
      source_kind=fact.source_kind,
      source_document_id=_uuid(fact.source_document_id),
      source_extraction_id=_uuid(fact.source_extraction_id),
      evidence=None if fact.evidence is None else json_ready(dict(fact.evidence)),
      confidence=fact.confidence,
      rationale=fact.rationale,
      asserted_by_agent_id=_uuid(fact.asserted_by_agent_id),
      approved_by_user_id=_uuid(fact.approved_by_user_id),
    )
    async with session.begin_nested():
      return await record_company_fact(session, assertion)
  except Exception as err:
    raise RuntimeError(f"fact record failed: {_message(err)}") from err


def _first(found: Fetched, context: str) -> dict[str, Any] | None:
  if found.error is not None:
    raise db_error(found.error, context)
  return found.first


def _skipped(reason: str) -> dict[str, Any]:
  return {"status": "skipped", "reason": reason}


async def record_facts_for_document(session: AsyncSession, document_id: UUID | str) -> dict[str, Any]:
  """The settled fields of a document's current record become facts about the company (registrations, decisions) or about its
  agreement: `{status: 'recorded', facts, subjectKind}`, `{status: 'skipped', reason}` or `{status: 'error', reason}`.
  Each fact is recorded in a savepoint of its own, so a failure part-way keeps the ones before it."""
  try:
    document = _first(await repository.document_to_derive(session, document_id), "document fetch failed")
    if document is None:
      return _skipped("not_found")
    if document["admission_state"] != "admitted":
      return _skipped("not_admitted")
    extraction = _first(await repository.current_extraction(session, str(document_id)), "extraction fetch failed")
    if extraction is None:
      return _skipped("no_extraction")
    if not has_fact_predicates(extraction["schema_type"]):
      return _skipped("no_predicates")
    drafts = derive_facts(schema_type=extraction["schema_type"], payload=extraction["payload"], review_fields=extraction["review_fields"])
    subject_kind: FactSubjectKind = drafts[0].subject_kind if drafts else "company"
    subject_id = document["company_id"]
    if subject_kind == "agreement":
      agreement = _first(await repository.agreement_of_document(session, document_id), "agreement fetch failed")
      if agreement is None:
        return _skipped("no_agreement")
      subject_id = agreement["id"]
    for draft in drafts:
      fact = RecordFactInput(
        company_id=document["company_id"],
        subject_kind=draft.subject_kind,
        subject_id=subject_id,
        predicate=draft.predicate,
        value=draft.value,
        value_text=draft.value_text,
        single_valued=draft.single_valued,
        valid_from=draft.valid_from,
        valid_to=draft.valid_to,
        source_kind="extraction",
        source_document_id=document_id,
        source_extraction_id=extraction["id"],
        evidence={"document_id": str(document_id), **draft.evidence, "extraction_id": str(extraction["id"]), "at": now_iso()},
      )
      await record_fact(session, fact)
    return {"status": "recorded", "facts": len(drafts), "subjectKind": subject_kind}
  except Exception as err:
    return {"status": "error", "reason": js_slice(_message(err), 300)}


async def list_live_facts(
  session: AsyncSession, company_id: UUID | str, subject_kind: FactSubjectKind, subject_id: str, as_of: str | None = None
) -> list[dict[str, Any]]:
  """Live facts of a subject: believed now, not deprecated, confirmed; with `as_of`, valid on that day."""
  found = await repository.live_facts(session, company_id, subject_kind, subject_id, as_of)
  if found.error is not None:
    raise db_error(found.error, "facts fetch failed")
  return found.rows


async def fact_history(
  session: AsyncSession, company_id: UUID | str, subject_kind: FactSubjectKind, subject_id: str, predicate: str | None = None
) -> list[dict[str, Any]]:
  """Every reading a subject ever had, newest belief first, optionally one predicate."""
  found = await repository.fact_history(session, company_id, subject_kind, subject_id, predicate or None)
  if found.error is not None:
    raise db_error(found.error, "fact history fetch failed")
  return found.rows


async def revert_fact(session: AsyncSession, fact_id: UUID, reason: str) -> UUID | None:
  """Deprecates a fact with a reason and reinstates what it superseded; returns the reinstated fact id, if any."""
  try:
    async with session.begin_nested():
      return await revert_company_fact(session, fact_id, reason)
  except Exception as err:
    raise RuntimeError(f"fact revert failed: {err}") from err
