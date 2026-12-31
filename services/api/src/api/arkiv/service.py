"""Arkiv services: what the other modules and the routes call. What is still a stub waits for the rest of arkiv.api.01 and
arkiv.api.02 (PLAN 4.10)."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, NotRequired, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.arkiv.agreements.derive import DeadlineDraft, ObligationDraft
from api.arkiv.events import capture_arkiv_event
from api.arkiv.flag import arkiv_brain_rollout, arkiv_section_rollout, is_arkiv_brain_enabled, is_arkiv_section_enabled
from api.common.port_stub import PortStub

__all__ = [
  "FIELD_PREDICATES",
  "FieldPredicate",
  "LinkByPersonResult",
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
  "link_by_person",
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


async def sync_obligations(session: AsyncSession, company_id: UUID, agreement_id: str, drafts: Sequence[ObligationDraft], today: str) -> int:
  """src/lib/arkiv/agreements/store.ts syncObligations: the agreement's expected payments inside the horizon become its
  agreement_obligations rows, what a person or a bank transaction settled left alone; answers how many the drafts are. Stub
  (PLAN 4.10), needed by corporate.api.05 (the manual agreements)."""
  raise PortStub("src/lib/arkiv/agreements/store.ts:syncObligations")


async def sync_agreement_deadlines(
  session: AsyncSession,
  company_id: UUID,
  agreement_id: str,
  deadlines: Sequence[DeadlineDraft],
  today: str,
  *,
  document_id: str | None,
  note_for: Callable[[DeadlineDraft], str],
) -> int:
  """src/lib/arkiv/agreements/store.ts syncAgreementDeadlines: the agreement's dates in Viktiga datum, one row per key
  (agreement:<id>:<key>), those it no longer implies removed; answers how many the drafts are. Stub (PLAN 4.10), needed by
  corporate.api.05 (the manual agreements)."""
  raise PortStub("src/lib/arkiv/agreements/store.ts:syncAgreementDeadlines")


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


def document_date(doc_type: str | None, payload: Mapping[str, Any] | None) -> str | None:
  """src/lib/arkiv/documents/title.ts documentDate: the date printed on the document (issued, signed, decided or held), None
  when the record has none. Stub, needed by GET /arkiv/documents; arkiv.api.01's own."""
  raise PortStub("src/lib/arkiv/documents/title.ts:documentDate")


def underlag_payload(extracted: Mapping[str, Any] | None, doc_type: str | None) -> dict[str, Any]:
  """src/lib/arkiv/documents/title.ts underlagPayload: the Underlag reader's fields (extracted_data) in the payload shape
  the title and the date read. Stub, needed by GET /arkiv/documents and /arkiv/documents/{id}; arkiv.api.01's own."""
  raise PortStub("src/lib/arkiv/documents/title.ts:underlagPayload")


# What the two arkiv crons (api.arkiv.jobs) call; the rest of arkiv.api.01 and arkiv.api.02 port them.


@dataclass(frozen=True, slots=True)
class ObserveSummary:
  """ObserveSummary of src/lib/arkiv/agreements/observe.ts."""

  checked: int
  matched: int
  missed: int


async def observe_obligations(session: AsyncSession, company_id: str, today: str, *, agreement_ids: Sequence[str] | None = None) -> ObserveSummary:
  """src/lib/arkiv/agreements/observe.ts observeObligations: the company's expected payments (or those of `agreement_ids`)
  compared with its bank transactions. Stub, arkiv.api.01's own."""
  raise PortStub("src/lib/arkiv/agreements/observe.ts:observeObligations")


def needs_rederivation(derived_at: datetime) -> bool:
  """src/lib/arkiv/agreements/store.ts needsRederivation: the derivation is older than a week. Stub, arkiv.api.01's own."""
  raise PortStub("src/lib/arkiv/agreements/store.ts:needsRederivation")


async def derive_company_facts(session: AsyncSession, company_id: str, today: str, account_name: Callable[[str], str | None]) -> dict[str, int]:
  """src/lib/arkiv/facts/derive-company.ts deriveCompanyFacts: the company's facts from the ledger, the registers and the
  Bolagsverket snapshot, as `{recorded, retired}`. Stub, arkiv.api.02's."""
  raise PortStub("src/lib/arkiv/facts/derive-company.ts:deriveCompanyFacts")


async def lint_companies(session: AsyncSession, company_ids: Sequence[str], today: str) -> dict[str, dict[str, Any]]:
  """src/lib/arkiv/lint/run.ts lintCompanies: per company `{findings, opened, closed, autonomy}`, or `{error}` for one whose
  lint failed. Stub, arkiv.api.02's."""
  raise PortStub("src/lib/arkiv/lint/run.ts:lintCompanies")


async def refresh_stale_graphs(session: AsyncSession, company_ids: Sequence[str], limit: int, today: str) -> dict[str, int]:
  """src/lib/arkiv/graph/snapshot.ts refreshStaleGraphs: rebuild at most `limit` stale graphs, as `{refreshed, failed}`.
  Stub, arkiv.api.02's."""
  raise PortStub("src/lib/arkiv/graph/snapshot.ts:refreshStaleGraphs")


# What documents.api.02's extraction (src/lib/documents/extract/) needs of arkiv (stubs/documents.csv).


class FieldPredicate(TypedDict):
  """src/lib/arkiv/facts/predicates.ts FieldPredicate: which settled field of an extraction schema feeds which
  predicate, and which fields date the start and end of its validity."""

  field: str
  predicate: str
  validFromField: NotRequired[str]
  validToField: NotRequired[str]


FIELD_PREDICATES: dict[str, list[FieldPredicate]] = {
  "registration.bolagsverket": [
    {"field": "company_name", "predicate": "legal_name"},
    {"field": "org_number", "predicate": "org_number"},
    {"field": "registered_office", "predicate": "registered_office"},
    {"field": "postal_address", "predicate": "postal_address"},
    {"field": "registration_date", "predicate": "registration_date"},
    {"field": "share_capital", "predicate": "share_capital"},
    {"field": "share_count", "predicate": "share_count"},
    {"field": "board_members", "predicate": "board"},
    {"field": "signatories_rule", "predicate": "signatories_rule"},
    {"field": "auditor", "predicate": "auditor"},
    {"field": "fiscal_year", "predicate": "fiscal_year"},
    {"field": "business_description", "predicate": "business_description"},
  ],
  "decision.skatteverket": [
    {"field": "f_skatt", "predicate": "f_skatt", "validFromField": "f_skatt_from"},
    {"field": "vat_registered", "predicate": "vat_registered", "validFromField": "vat_from"},
    {"field": "vat_period", "predicate": "vat_period"},
    {"field": "vat_method", "predicate": "vat_method"},
    {"field": "employer_registered", "predicate": "employer_registered", "validFromField": "employer_from"},
  ],
  "agreement.rental": [
    {"field": "landlord_name", "predicate": "counterparty_name"},
    {"field": "landlord_org_number", "predicate": "counterparty_org_number"},
    {"field": "premises_address", "predicate": "premises_address"},
    {"field": "starts_on", "predicate": "starts_on"},
    {"field": "ends_on", "predicate": "ends_on"},
    {"field": "notice_months", "predicate": "notice_months"},
    {"field": "renewal_terms", "predicate": "renewal_terms"},
    {"field": "deposit_amount", "predicate": "deposit_amount"},
    {"field": "index_clause", "predicate": "index_clause"},
    {"field": "signed_on", "predicate": "signed_on"},
    {"field": "monthly_rent", "predicate": "amount"},
    {"field": "rent_currency", "predicate": "currency"},
  ],
  "agreement.lease": [
    {"field": "lessor_name", "predicate": "counterparty_name"},
    {"field": "lessor_org_number", "predicate": "counterparty_org_number"},
    {"field": "object_description", "predicate": "object_description"},
    {"field": "currency", "predicate": "currency"},
    {"field": "term_months", "predicate": "term_months"},
    {"field": "starts_on", "predicate": "starts_on"},
    {"field": "ends_on", "predicate": "ends_on"},
    {"field": "residual_value", "predicate": "residual_value"},
    {"field": "first_payment", "predicate": "first_payment"},
    {"field": "interest_rate", "predicate": "interest_rate"},
    {"field": "signed_on", "predicate": "signed_on"},
    {"field": "monthly_fee", "predicate": "amount"},
  ],
  "agreement.loan": [
    {"field": "lender_name", "predicate": "counterparty_name"},
    {"field": "lender_org_number", "predicate": "counterparty_org_number"},
    {"field": "principal", "predicate": "principal"},
    {"field": "currency", "predicate": "currency"},
    {"field": "interest_rate", "predicate": "interest_rate"},
    {"field": "interest_terms", "predicate": "interest_terms"},
    {"field": "term_months", "predicate": "term_months"},
    {"field": "amortisation_free_months", "predicate": "amortisation_free_months"},
    {"field": "instalment_frequency", "predicate": "instalment_frequency"},
    {"field": "security", "predicate": "security"},
    {"field": "conversion_terms", "predicate": "conversion_terms"},
    {"field": "loan_number", "predicate": "loan_number"},
    {"field": "signed_on", "predicate": "signed_on"},
    {"field": "disbursed_on", "predicate": "starts_on"},
    {"field": "maturity_on", "predicate": "ends_on"},
    {"field": "instalment_amount", "predicate": "amount"},
  ],
  "agreement.subscription": [
    {"field": "provider_name", "predicate": "counterparty_name"},
    {"field": "provider_org_number", "predicate": "counterparty_org_number"},
    {"field": "service_description", "predicate": "service_description"},
    {"field": "currency", "predicate": "currency"},
    {"field": "fee_period", "predicate": "fee_period"},
    {"field": "starts_on", "predicate": "starts_on"},
    {"field": "ends_on", "predicate": "ends_on"},
    {"field": "notice_period", "predicate": "notice_period"},
    {"field": "auto_renewal", "predicate": "auto_renewal"},
    {"field": "signed_on", "predicate": "signed_on"},
    {"field": "fee_amount", "predicate": "amount"},
  ],
  "agreement.insurance": [
    {"field": "insurer_name", "predicate": "counterparty_name"},
    {"field": "insurer_org_number", "predicate": "counterparty_org_number"},
    {"field": "policy_number", "predicate": "policy_number"},
    {"field": "cover_description", "predicate": "cover_description"},
    {"field": "currency", "predicate": "currency"},
    {"field": "deductible_amount", "predicate": "deductible_amount"},
    {"field": "starts_on", "predicate": "starts_on"},
    {"field": "ends_on", "predicate": "ends_on"},
    {"field": "notice_months", "predicate": "notice_months"},
    {"field": "auto_renewal", "predicate": "auto_renewal"},
    {"field": "signed_on", "predicate": "signed_on"},
    {"field": "premium_amount", "predicate": "amount"},
    {"field": "premium_period", "predicate": "fee_period"},
  ],
  "agreement.employment": [
    {"field": "employee_name", "predicate": "employee_name"},
    {"field": "role_title", "predicate": "role_title"},
    {"field": "employment_form", "predicate": "employment_form"},
    {"field": "starts_on", "predicate": "starts_on"},
    {"field": "ends_on", "predicate": "ends_on"},
    {"field": "currency", "predicate": "currency"},
    {"field": "hours_per_week", "predicate": "hours_per_week"},
    {"field": "vacation_days", "predicate": "vacation_days"},
    {"field": "notice_months", "predicate": "notice_months"},
    {"field": "collective_agreement", "predicate": "collective_agreement"},
    {"field": "signed_on", "predicate": "signed_on"},
    {"field": "monthly_salary", "predicate": "amount"},
  ],
  "agreement.shareholder": [
    {"field": "parties_summary", "predicate": "parties_summary"},
    {"field": "transfer_restrictions", "predicate": "transfer_restrictions"},
    {"field": "drag_along", "predicate": "drag_along"},
    {"field": "tag_along", "predicate": "tag_along"},
    {"field": "board_composition", "predicate": "board_composition"},
    {"field": "reserved_matters", "predicate": "reserved_matters"},
    {"field": "ends_on", "predicate": "ends_on"},
    {"field": "signed_on", "predicate": "signed_on"},
    {"field": "effective_on", "predicate": "starts_on"},
  ],
  "agreement.investment": [
    {"field": "investor_name", "predicate": "counterparty_name"},
    {"field": "investor_org_number", "predicate": "counterparty_org_number"},
    {"field": "investment_amount", "predicate": "investment_amount"},
    {"field": "currency", "predicate": "currency"},
    {"field": "price_per_share", "predicate": "price_per_share"},
    {"field": "pre_money_valuation", "predicate": "pre_money_valuation"},
    {"field": "closing_on", "predicate": "closing_on"},
    {"field": "signed_on", "predicate": "signed_on"},
    {"field": "share_count", "predicate": "shares_subscribed"},
  ],
  "agreement.customer": [
    {"field": "customer_name", "predicate": "counterparty_name"},
    {"field": "customer_org_number", "predicate": "counterparty_org_number"},
    {"field": "service_description", "predicate": "service_description"},
    {"field": "currency", "predicate": "currency"},
    {"field": "fee_period", "predicate": "fee_period"},
    {"field": "starts_on", "predicate": "starts_on"},
    {"field": "ends_on", "predicate": "ends_on"},
    {"field": "notice_months", "predicate": "notice_months"},
    {"field": "signed_on", "predicate": "signed_on"},
    {"field": "fee_amount", "predicate": "amount"},
  ],
  "agreement.other": [
    {"field": "counterparty_name", "predicate": "counterparty_name"},
    {"field": "counterparty_org_number", "predicate": "counterparty_org_number"},
    {"field": "subject", "predicate": "subject"},
    {"field": "amount", "predicate": "amount"},
    {"field": "currency", "predicate": "currency"},
    {"field": "starts_on", "predicate": "starts_on"},
    {"field": "ends_on", "predicate": "ends_on"},
    {"field": "notice_months", "predicate": "notice_months"},
    {"field": "signed_on", "predicate": "signed_on"},
  ],
  "minutes.board": [
    {"field": "decisions", "predicate": "minutes_decisions", "validFromField": "meeting_date"},
  ],
  "minutes.agm": [
    {"field": "decisions", "predicate": "minutes_decisions", "validFromField": "meeting_date"},
    {"field": "dividend_amount", "predicate": "dividend_decided", "validFromField": "meeting_date"},
    {"field": "board_elected", "predicate": "board_elected", "validFromField": "meeting_date"},
    {"field": "auditor_elected", "predicate": "auditor_elected", "validFromField": "meeting_date"},
  ],
  "share_subscription_list": [
    {"field": "price_per_share", "predicate": "share_issue_price", "validFromField": "decision_date"},
  ],
  "annual_report": [
    {"field": "revenue", "predicate": "annual_revenue", "validFromField": "fiscal_year_start", "validToField": "fiscal_year_end"},
    {"field": "net_result", "predicate": "annual_net_result", "validFromField": "fiscal_year_start", "validToField": "fiscal_year_end"},
    {"field": "total_assets", "predicate": "annual_total_assets", "validFromField": "fiscal_year_start", "validToField": "fiscal_year_end"},
    {"field": "equity", "predicate": "annual_equity", "validFromField": "fiscal_year_start", "validToField": "fiscal_year_end"},
    {"field": "employees_average", "predicate": "employees_average", "validFromField": "fiscal_year_start", "validToField": "fiscal_year_end"},
    {"field": "auditor_report", "predicate": "auditor_report", "validFromField": "fiscal_year_start", "validToField": "fiscal_year_end"},
  ],
  "filing.bolagsverket": [
    {"field": "changes_summary", "predicate": "bolagsverket_filing", "validFromField": "filed_on"},
  ],
}
"""src/lib/arkiv/facts/predicates.ts FIELD_PREDICATES, as a value stub (RULINGS 1): extract/eager.ts reads the fact
fields of a company's own documents on arrival. Pinned to the TS by tests/parity/documents (field_predicates); arkiv
replaces it with its port of predicates.ts."""


def audit_one_in(level: int | None) -> int:
  """src/lib/arkiv/lint/autonomy.ts auditOneIn: one settled record in this many goes to a person at the company's
  earned autonomy level for a document type (20 at level 0 and for an unknown level). Stub (PLAN 4.10), needed by
  documents.api.02."""
  raise PortStub("src/lib/arkiv/lint/autonomy.ts:auditOneIn")


# What documents.api.03's pipeline queue and reader (src/lib/documents/jobs, read/) need of arkiv (stubs/documents.csv).


async def record_arkiv_usage(session: AsyncSession, company_id: str, activity: str, units: float = 1) -> None:
  """src/lib/arkiv/usage.ts recordArkivUsage: count `units` (rounded) of an activity ('documents' | 'pages_read' |
  'pages_vision' | 'extractions' | 'asks') for the company today, through the `arkiv_usage_add` RPC. Nothing for a
  non-positive or non-finite count; never raises (a failure is logged). Stub (PLAN 4.10), needed by documents.api.03."""
  raise PortStub("src/lib/arkiv/usage.ts:recordArkivUsage")


async def derive_document(session: AsyncSession, document_id: str) -> dict[str, Any]:
  """src/lib/arkiv/agreements/store.ts deriveDocument: the agreement, obligations and deadlines a document's current
  record derives. `{status: 'derived', agreementId, obligations, deadlines, counterparty, waitingOn}`,
  `{status: 'skipped', reason}` or `{status: 'error', reason}`. Stub (PLAN 4.10), needed by documents.api.03."""
  raise PortStub("src/lib/arkiv/agreements/store.ts:deriveDocument")


async def record_facts_for_document(session: AsyncSession, document_id: str) -> dict[str, Any]:
  """src/lib/arkiv/facts/store.ts recordFactsForDocument: the settled fields of the document's current record as facts
  about the company or its agreement. `{status: 'recorded', facts, subjectKind}`, `{status: 'skipped', reason}` or
  `{status: 'error', reason}`. Stub (PLAN 4.10), needed by documents.api.03."""
  raise PortStub("src/lib/arkiv/facts/store.ts:recordFactsForDocument")


def settings_mismatches(facts: list[Any], settings: Any) -> list[Any]:
  """src/lib/arkiv/lint/checks.ts settingsMismatches: the archive facts that contradict the company settings (an
  org_number fact naming the stored number in another form is no mismatch). Stub (tests only: platform.delta.07's org-number-doors test)."""
  raise PortStub("src/lib/arkiv/lint/checks.ts:settingsMismatches")
