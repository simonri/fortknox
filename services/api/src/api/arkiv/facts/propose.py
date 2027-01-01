"""The commit of an approved arkiv_propose_fact (port of src/lib/arkiv/facts/propose.ts)."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.pending.schemas.arkiv_propose_fact import ArkivProposeFactParams
from api.arkiv import repository
from api.arkiv.facts.store import RecordFactInput, record_fact
from api.arkiv.numbers import json_ready, now_iso
from api.arkiv.predicates import FactSubjectKind, predicate_def
from api.common.db_error import db_error
from api.common.zod import safe_parse
from api.documents.provenance import software_agent

PROPOSER_NAME: Final = "mcp.propose_fact"
PROPOSER_VERSION: Final = "1"
"""The agent identity every approved proposal is asserted by."""


@dataclass(frozen=True, slots=True)
class ProposeFactRefusal:
  error: str
  status: int


async def commit_arkiv_propose_fact(
  session: AsyncSession, user_id: UUID | str, company_id: UUID | str, params: Mapping[str, Any]
) -> dict[str, Any] | ProposeFactRefusal:
  """Records the fact with the agent as asserter and the approver as approved_by; answers the commit's data. The subject must
  be the company's own; an unknown predicate is refused here even if it slipped past staging."""
  parsed = safe_parse(ArkivProposeFactParams, dict(params))
  if parsed.error is not None:
    issue = parsed.error.issues[0]
    return ProposeFactRefusal(f"Invalid {'.'.join(str(p) for p in issue.path)}: {issue.message}", 400)
  proposal: ArkivProposeFactParams = parsed.data
  definition = predicate_def(proposal.predicate)
  if definition is None:
    return ProposeFactRefusal("Okänt faktum: predikatet finns inte i vokabulären.", 400)
  if definition.subject != proposal.subject_kind:
    return ProposeFactRefusal(f"Faktumet {proposal.predicate} gäller {definition.subject}, inte {proposal.subject_kind}.", 400)
  if not await _subject_belongs(session, company_id, proposal.subject_kind, proposal.subject_id):
    return ProposeFactRefusal("Ämnet hittades inte i bolaget.", 404)

  evidence = proposal.evidence
  fact_id = await record_fact(
    session,
    RecordFactInput(
      company_id=company_id,
      subject_kind=proposal.subject_kind,
      subject_id=proposal.subject_id,
      predicate=proposal.predicate,
      value=proposal.value,
      single_valued=definition.single_valued,
      valid_from=proposal.valid_from,
      valid_to=proposal.valid_to,
      source_kind="agent",
      source_document_id=evidence.document_id if evidence else None,
      evidence={"document_id": evidence.document_id, "page": evidence.page, "quote": evidence.quote, "at": now_iso()} if evidence else None,
      rationale=proposal.rationale,
      asserted_by_agent_id=await software_agent(session, PROPOSER_NAME, PROPOSER_VERSION),
      approved_by_user_id=user_id,
    ),
  )
  return {
    "fact_id": str(fact_id),
    "subject_kind": proposal.subject_kind,
    "subject_id": proposal.subject_id,
    "predicate": proposal.predicate,
    "value": json_ready(proposal.value),
  }


async def _subject_belongs(session: AsyncSession, company_id: UUID | str, kind: FactSubjectKind, subject_id: str) -> bool:
  if kind == "company":
    return subject_id == str(company_id)
  found = await repository.subject_of_company(session, company_id, "agreements" if kind == "agreement" else "parties", subject_id)
  if found.error is not None:
    raise db_error(found.error, "subject lookup failed")
  return found.first is not None
