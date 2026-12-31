"""Arkiv services: what the other modules and the routes call. What is still a stub waits for
arkiv.api.02 (PLAN 4.10). api.arkiv.ask is imported on its own: it reads documents, whose reader counts its pages here."""

from collections.abc import Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.arkiv.agreements.derive import agreement_kind_for
from api.arkiv.agreements.observe import ObserveSummary, observe_obligations
from api.arkiv.agreements.store import (
  WithdrawOutcome,
  derive_document,
  needs_rederivation,
  sync_agreement_deadlines,
  sync_obligations,
  withdraw_derived_agreement,
)
from api.arkiv.documents.title import document_date, document_title, underlag_payload
from api.arkiv.events import capture_arkiv_event
from api.arkiv.facts.derive_company import derive_company_facts
from api.arkiv.facts.store import record_facts_for_document
from api.arkiv.flag import arkiv_brain_rollout, arkiv_section_rollout, is_arkiv_brain_enabled, is_arkiv_section_enabled
from api.arkiv.graph.snapshot import mark_company_graph_stale
from api.arkiv.predicates import FIELD_PREDICATES, FieldPredicate, has_fact_predicates
from api.arkiv.usage import record_arkiv_usage
from api.common.port_stub import PortStub

__all__ = [
  "FIELD_PREDICATES",
  "FieldPredicate",
  "ObserveSummary",
  "WithdrawOutcome",
  "agreement_kind_for",
  "arkiv_brain_rollout",
  "arkiv_section_rollout",
  "audit_one_in",
  "capture_arkiv_event",
  "derive_company_facts",
  "derive_document",
  "document_date",
  "document_title",
  "has_fact_predicates",
  "is_arkiv_brain_enabled",
  "is_arkiv_section_enabled",
  "lint_companies",
  "mark_company_graph_stale",
  "needs_rederivation",
  "observe_obligations",
  "record_arkiv_usage",
  "record_facts_for_document",
  "refresh_stale_graphs",
  "settings_mismatches",
  "sync_agreement_deadlines",
  "sync_obligations",
  "underlag_payload",
  "withdraw_derived_agreement",
]


# What the two arkiv crons (api.arkiv.jobs) call; arkiv.api.02 ports them.


async def lint_companies(session: AsyncSession, company_ids: Sequence[str], today: str) -> dict[str, dict[str, Any]]:
  """src/lib/arkiv/lint/run.ts lintCompanies: per company `{findings, opened, closed, autonomy}`, or `{error}` for one whose
  lint failed. Stub, arkiv.api.02's."""
  raise PortStub("src/lib/arkiv/lint/run.ts:lintCompanies")


async def refresh_stale_graphs(session: AsyncSession, company_ids: Sequence[str], limit: int, today: str) -> dict[str, int]:
  """src/lib/arkiv/graph/snapshot.ts refreshStaleGraphs: rebuild at most `limit` stale graphs, as `{refreshed, failed}`.
  Stub, arkiv.api.02's."""
  raise PortStub("src/lib/arkiv/graph/snapshot.ts:refreshStaleGraphs")


# What documents.api.02's extraction (src/lib/documents/extract/) needs of arkiv (stubs/documents.csv).


def audit_one_in(level: int | None) -> int:
  """src/lib/arkiv/lint/autonomy.ts auditOneIn: one settled record in this many goes to a person at the company's
  earned autonomy level for a document type (20 at level 0 and for an unknown level). Stub (PLAN 4.10), needed by
  documents.api.02."""
  raise PortStub("src/lib/arkiv/lint/autonomy.ts:auditOneIn")


def settings_mismatches(facts: list[Any], settings: Any) -> list[Any]:
  """src/lib/arkiv/lint/checks.ts settingsMismatches: the archive facts that contradict the company settings (an
  org_number fact naming the stored number in another form is no mismatch). Stub (tests only: platform.delta.07's org-number-doors test)."""
  raise PortStub("src/lib/arkiv/lint/checks.ts:settingsMismatches")
