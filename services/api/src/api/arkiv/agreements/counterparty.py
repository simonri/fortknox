"""The other party of an agreement as a row in `parties` (port of src/lib/arkiv/agreements/counterparty.ts), reusing the
party suggestion RPC so a document-born party carries its facts and lands in Motparter as a suggestion. A printed
organisation number is a proven identity; a name alone is a guess, and a name that fits several parties is left alone
rather than linked to the wrong one."""

from dataclasses import dataclass
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.arkiv import repository
from api.common.invariants.org_number import normalize_org_number
from api.common.zod import js_trim
from api.parties.ledger_key import ledger_key
from api.parties.rpc import apply_party_suggestions


class Citation(TypedDict):
  page: int | None
  quote: str | None


@dataclass(frozen=True, slots=True)
class CounterpartyInput:
  company_id: UUID | str
  # The person who brought the document; a created party is filed under them.
  user_id: UUID | str
  document_id: UUID | str
  name: str | None
  org_number: str | None
  # Where the name or number stands in the document.
  citation: Citation | None = None


@dataclass(frozen=True, slots=True)
class LinkedCounterparty:
  party_id: str
  basis: Literal["proven", "guessed"]
  method: Literal["org_number", "name"]
  confidence: float
  created: bool


@dataclass(frozen=True, slots=True)
class UnlinkedCounterparty:
  reason: Literal["no_identity", "ambiguous"]
  party_id: None = None


type CounterpartyResolution = LinkedCounterparty | UnlinkedCounterparty


async def resolve_counterparty(session: AsyncSession, input_: CounterpartyInput) -> CounterpartyResolution:
  org_number = normalize_org_number(input_.org_number)
  name = js_trim(input_.name or "") or None
  key = ledger_key(name) if name else ""

  if org_number:
    if existing := await repository.party_by_org_number(session, input_.company_id, org_number):
      return LinkedCounterparty(existing, "proven", "org_number", 1, created=False)
    await _suggest_party(session, input_, key=key or org_number, name=name, org_number=org_number)
    if created := await repository.party_by_org_number(session, input_.company_id, org_number):
      return LinkedCounterparty(created, "proven", "org_number", 1, created=True)

  if not key or not name:
    return UnlinkedCounterparty("no_identity")
  by_name = await repository.parties_by_name(session, input_.company_id, key, name)
  if len(by_name) > 1:
    return UnlinkedCounterparty("ambiguous")
  if by_name:
    return LinkedCounterparty(by_name[0], "guessed", "name", 0.7, created=False)
  await _suggest_party(session, input_, key=key, name=name, org_number=None)
  suggested = await repository.parties_by_name(session, input_.company_id, key, name)
  if len(suggested) == 1:
    return LinkedCounterparty(suggested[0], "guessed", "name", 0.6, created=True)
  return UnlinkedCounterparty("ambiguous" if suggested else "no_identity")


async def _suggest_party(session: AsyncSession, input_: CounterpartyInput, *, key: str, name: str | None, org_number: str | None) -> None:
  document_id = str(input_.document_id)
  citation = input_.citation
  reference = {"document_id": document_id, "page": citation["page"] if citation else None, "cited_text": citation["quote"] if citation else None}
  item: dict[str, Any] = {
    "key": key,
    "display_name": name if name is not None else org_number,
    "legal_name": name,
    "kind": "company",
    "origin": "document",
    "org_number": org_number,
    "alias_keys": [],
    "facts": [
      {"field": field, "value": value, "source": "document", "reference": reference}
      for field, value in (("org_number", org_number), ("legal_name", name))
      if value
    ],
    "identities": [],
    "reason": {"source": "arkiv", "document_id": document_id},
  }
  try:
    await apply_party_suggestions(session, input_.company_id, input_.user_id, [item])
  except Exception as err:
    raise RuntimeError(f"party suggestion failed: {err}") from err
