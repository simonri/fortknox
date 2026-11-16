"""Arkiv services. Stubs for the parts other modules need before arkiv is ported (PLAN 4.10)."""

from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


def is_arkiv_section_enabled(company_id: str | None) -> bool:
  """src/lib/arkiv/flag.ts isArkivSectionEnabled: the Arkiv sidebar section rollout. ARKIV_COMPANY_IDS '*' is on for
  every company, a comma-separated list for those companies; unset (or no company) is off."""
  raise PortStub("src/lib/arkiv/flag.ts:isArkivSectionEnabled")


def is_arkiv_enabled(company_id: Any) -> bool:
  """src/lib/arkiv/flag.ts isArkivEnabled: the shelf, on for every company; a company id is still required. Stub
  (PLAN 4.10), needed by documents.api.01."""
  raise PortStub("src/lib/arkiv/flag.ts:isArkivEnabled")


def is_arkiv_brain_enabled(company_id: Any) -> bool:
  """src/lib/arkiv/flag.ts isArkivBrainEnabled: the brain (extraction, facts, agreements), only for the companies in
  ARKIV_BRAIN_COMPANY_IDS (ids or '*'; unset is nobody). Stub (PLAN 4.10), needed by documents.api.01."""
  raise PortStub("src/lib/arkiv/flag.ts:isArkivBrainEnabled")


def capture_arkiv_event(event: str, properties: dict[str, Any]) -> None:
  """src/lib/arkiv/events.ts captureArkivEvent: one PostHog product event (`companyId`, optional `userId`, the rest
  properties). Never throws. Stub (PLAN 4.10), needed by documents.api.01 (the classifier)."""
  raise PortStub("src/lib/arkiv/events.ts:captureArkivEvent")


async def mark_company_graph_stale(session: AsyncSession, company_id: str) -> None:
  """src/lib/arkiv/graph/snapshot.ts markCompanyGraphStale: the next graph read rebuilds. Never throws. Stub (PLAN
  4.10), needed by documents.api.01 (the classifier)."""
  raise PortStub("src/lib/arkiv/graph/snapshot.ts:markCompanyGraphStale")


@dataclass(frozen=True, slots=True)
class WithdrawOutcome:
  """`{status: 'withdrawn', agreementId, facts, deadlines} | {status: 'skipped', reason} | {status: 'error', reason}`."""

  status: Literal["withdrawn", "skipped", "error"]
  agreement_id: str | None = None
  reason: str | None = None
  facts: int = 0
  deadlines: int = 0


async def withdraw_derived_agreement(session: AsyncSession, document_id: str, new_doc_type: str, reason: str) -> WithdrawOutcome:
  """src/lib/arkiv/agreements/store.ts withdrawDerivedAgreement: a person retyped the document, so the agreement its
  old reading derived (with its facts and deadlines) goes, unless the new type is the same kind. Stub (PLAN 4.10),
  needed by documents.api.01 (POST /documents/{id}/classification)."""
  raise PortStub("src/lib/arkiv/agreements/store.ts:withdrawDerivedAgreement")


@dataclass(frozen=True, slots=True)
class LinkByPersonResult:
  """`{id} | {conflict: true}`."""

  id: str | None = None
  conflict: bool = False


async def link_by_person(
  session: AsyncSession, *, company_id: str, document_id: str, user_id: str, target_kind: Literal["party", "agreement", "asset"], target_id: str
) -> LinkByPersonResult:
  """src/lib/arkiv/agreements/store.ts linkByPerson: a person links a document to a party, an agreement or an asset
  (basis proven, method person); `conflict` when the live link exists. Stub (PLAN 4.10), needed by documents.api.01
  (POST /documents/{id}/links)."""
  raise PortStub("src/lib/arkiv/agreements/store.ts:linkByPerson")


def agreement_kind_for(schema_type: str | None) -> str | None:
  """src/lib/arkiv/agreements/derive.ts agreementKindFor: the agreement kind an extraction schema derives, None for
  a schema that is not an agreement. Stub (PLAN 4.10), needed by documents.api.01."""
  raise PortStub("src/lib/arkiv/agreements/derive.ts:agreementKindFor")


def has_fact_predicates(schema_type: str | None) -> bool:
  """src/lib/arkiv/facts/predicates.ts hasFactPredicates: whether an extraction schema's fields record facts. Stub
  (PLAN 4.10), needed by documents.api.01."""
  raise PortStub("src/lib/arkiv/facts/predicates.ts:hasFactPredicates")


def document_title(*, doc_type: str | None, file_name: str, payload: Any, agreement_title: str | None = None) -> str:
  """src/lib/arkiv/documents/title.ts documentTitle: the title a document shows, from its type, record and file name.
  Stub (PLAN 4.10), needed by documents.api.01 (GET /documents/{id}/pipeline)."""
  raise PortStub("src/lib/arkiv/documents/title.ts:documentTitle")
