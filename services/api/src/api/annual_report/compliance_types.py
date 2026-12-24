"""Shapes of the årsredovisning's compliance checks as JSON carries them (src/lib/bokslut/arsredovisning/compliance-types.ts)."""

from typing import Any, Literal, NotRequired, TypedDict

from api.annual_report.types import ArsredovisningData
from api.annual_report.workflow_schemas import AuditorOpinion
from api.companies.accounting_framework import AccountingFramework, AccountingFrameworkSource
from api.money import Number

ANNUAL_REPORT_SCHEMA_VERSION = "1.0"

type AnnualReportFramework = AccountingFramework
type AnnualReportValidationStage = Literal["draft", "signing", "filing"]
type ParentGroupSize = Literal["none", "small", "large"]
type AnnualReportIssueSeverity = Literal["error", "warning", "info"]
type AnnualReportIssueSection = Literal["scope", "company", "management_report", "statements", "notes", "signatures", "agm", "filing"]
type SizeClassification = Literal["smaller", "larger", "unknown"]
type K2ReliefRule = Literal["eligible", "not_eligible", "unknown"]


class AnnualReportProfile(TypedDict):
  """Facts that determine whether the selected framework may be used. Nullable booleans are intentional: an unanswered
  eligibility question must never be interpreted as a legal assertion that the condition does not apply."""

  id: str | None
  company_id: str
  fiscal_period_id: str
  is_public_limited_company: bool | None
  is_in_liquidation: bool | None
  securities_traded_on_regulated_market: bool | None
  is_parent_company: bool | None
  parent_group_size: ParentGroupSize | None
  prepares_consolidated_accounts: bool | None
  has_foreign_branch: bool | None
  has_crypto_assets: bool | None
  has_share_based_payments: bool | None
  has_convertible_debt: bool | None
  building_revenue_share_pct: Number | None
  has_material_deferred_tax: bool | None
  # K3: the framework of the previous årsredovisning when Fortknox cannot tell (none: no previous one).
  previous_year_framework: Literal["k2", "k3", "none"] | None
  # K3: temporary differences other than obeskattade reserver (K3 29).
  has_other_temporary_differences: bool | None
  reporting_currency: Literal["SEK", "EUR"]
  auditor_report_required: bool | None
  auditor_report_included: bool
  # Registered revisionsbolag elected as revisor; None for a natural person.
  auditor_firm_name: str | None
  # What the revisionsberättelse says, for the revisorspåteckning; None until answered.
  auditor_opinion: AuditorOpinion | None
  dividend_prudence_confirmed: bool | None
  narrative_confirmed_at: str | None
  k2_assessment_confirmed_at: str | None
  signer_roster_confirmed_at: str | None
  updated_at: str | None


class AnnualReportDisclosureState(TypedDict):
  long_term_debt_over_five_years_confirmed: bool
  securities_pledged_confirmed: bool
  contingent_liabilities_confirmed: bool
  parent_company_confirmed: bool
  agm_disposition_outcome: Literal["proposal_approved", "alternative_decision"] | None
  agm_disposition_decision: str | None


class AnnualReportMetricsYear(TypedDict):
  employees: Number | None
  balance_sheet_total: Number | None
  net_revenue: Number | None


class AnnualReportSizeMetrics(TypedDict):
  current: AnnualReportMetricsYear
  previous: AnnualReportMetricsYear | None


class AnnualReportComplianceIssue(TypedDict):
  code: str
  severity: AnnualReportIssueSeverity
  section: AnnualReportIssueSection
  message: str
  remediation: NotRequired[str]


class AnnualReportEligibilityResult(TypedDict):
  k2_eligible: bool
  digital_filing_eligible: bool
  size_classification: SizeClassification
  k2_relief_rule: K2ReliefRule
  issues: list[AnnualReportComplianceIssue]
  digital_issues: list[AnnualReportComplianceIssue]


class AnnualReportValidationResult(TypedDict):
  stage: AnnualReportValidationStage
  ok: bool
  error_count: int
  warning_count: int
  issues: list[AnnualReportComplianceIssue]


class AnnualReportVersionValidationSnapshot(AnnualReportValidationResult):
  digital_filing_eligible: bool
  digital_issues: list[AnnualReportComplianceIssue]
  profile: AnnualReportProfile
  disclosures: AnnualReportDisclosureState
  eligibility: AnnualReportEligibilityResult


class CanonicalAnnualReport(TypedDict):
  schema_version: str
  generated_at: str
  company_id: str
  fiscal_period_id: str
  entity_type: str
  report: ArsredovisningData
  # Where the report's accounting_framework comes from, None when unknown. Outside the content hash.
  framework_source: AccountingFrameworkSource | None
  # Whether that source is a choice made for the year (an election, the year's locked årsredovisning, or a previous year that
  # was one): a company default is not, and which framework applies is then still the owner's to decide.
  framework_confirmed: bool
  profile: AnnualReportProfile
  disclosures: AnnualReportDisclosureState
  eligibility: AnnualReportEligibilityResult
  validation: AnnualReportValidationResult
  # The iXBRL input (ixbrl/types.ts IxbrlArsredovisningInput, closing.api.08).
  ixbrl: dict[str, Any] | None


class CertificateSigner(TypedDict):
  first_name: str
  last_name: str
  role: str


class AnnualReportVersionSummary(TypedDict):
  id: str
  version_number: int
  status: Literal["draft", "ready_for_signature", "signed", "filed", "registered", "superseded"]
  framework: AnnualReportFramework
  content_hash: str
  taxonomy_version: str | None
  entry_point: str | None
  finalized_at: str | None
  created_at: str
  digital_filing_eligible: NotRequired[bool]
  certificate_signer: NotRequired[CertificateSigner | None]


def compliance_issue(
  code: str, severity: AnnualReportIssueSeverity, section: AnnualReportIssueSection, message: str, remediation: str | None = None
) -> AnnualReportComplianceIssue:
  """An issue as its JSON carries it: without a remediation it has no such key."""
  issue: AnnualReportComplianceIssue = {"code": code, "severity": severity, "section": section, "message": message}
  if remediation is not None:
    issue["remediation"] = remediation
  return issue


def empty_annual_report_profile(company_id: str, fiscal_period_id: str) -> AnnualReportProfile:
  return {
    "id": None,
    "company_id": company_id,
    "fiscal_period_id": fiscal_period_id,
    "is_public_limited_company": None,
    "is_in_liquidation": None,
    "securities_traded_on_regulated_market": None,
    "is_parent_company": None,
    "parent_group_size": None,
    "prepares_consolidated_accounts": None,
    "has_foreign_branch": None,
    "has_crypto_assets": None,
    "has_share_based_payments": None,
    "has_convertible_debt": None,
    "building_revenue_share_pct": None,
    "has_material_deferred_tax": None,
    "previous_year_framework": None,
    "has_other_temporary_differences": None,
    "reporting_currency": "SEK",
    "auditor_report_required": None,
    "auditor_report_included": False,
    "auditor_firm_name": None,
    "auditor_opinion": None,
    "dividend_prudence_confirmed": None,
    "narrative_confirmed_at": None,
    "k2_assessment_confirmed_at": None,
    "signer_roster_confirmed_at": None,
    "updated_at": None,
  }
