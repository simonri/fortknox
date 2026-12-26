// Web copy of the types in Accounted's src/lib/bokslut/arsredovisning/compliance-types.ts that the årsredovisning page
// and its studio read. The canonical report and the empty profile are the API's (annual_report/compliance_types.py).

import type { AccountingFramework } from "@/types";
import type { AuditorOpinion } from "./workflow-schemas";

export type AnnualReportFramework = AccountingFramework;
export type AnnualReportValidationStage = "draft" | "signing" | "filing";

export type ParentGroupSize = "none" | "small" | "large";

/**
 * Facts that determine whether the selected framework may be used. Nullable
 * booleans are intentional: an unanswered eligibility question must never be
 * interpreted as a legal assertion that the condition does not apply.
 */
export interface AnnualReportProfile {
  id: string | null;
  company_id: string;
  fiscal_period_id: string;
  is_public_limited_company: boolean | null;
  is_in_liquidation: boolean | null;
  securities_traded_on_regulated_market: boolean | null;
  is_parent_company: boolean | null;
  parent_group_size: ParentGroupSize | null;
  prepares_consolidated_accounts: boolean | null;
  has_foreign_branch: boolean | null;
  has_crypto_assets: boolean | null;
  has_share_based_payments: boolean | null;
  has_convertible_debt: boolean | null;
  building_revenue_share_pct: number | null;
  has_material_deferred_tax: boolean | null;
  /** K3: the framework of the previous årsredovisning when Fortknox cannot tell (none: no previous one). */
  previous_year_framework: "k2" | "k3" | "none" | null;
  /** K3: temporary differences other than obeskattade reserver (K3 29). */
  has_other_temporary_differences: boolean | null;
  reporting_currency: "SEK" | "EUR";
  auditor_report_required: boolean | null;
  auditor_report_included: boolean;
  /** Registered revisionsbolag elected as revisor; null for a natural person. */
  auditor_firm_name: string | null;
  /** What the revisionsberättelse says, for the revisorspåteckning; null until answered. */
  auditor_opinion: AuditorOpinion | null;
  dividend_prudence_confirmed: boolean | null;
  narrative_confirmed_at: string | null;
  k2_assessment_confirmed_at: string | null;
  signer_roster_confirmed_at: string | null;
  updated_at: string | null;
}

export type AnnualReportIssueSeverity = "error" | "warning" | "info";

export interface AnnualReportComplianceIssue {
  code: string;
  severity: AnnualReportIssueSeverity;
  section:
    | "scope"
    | "company"
    | "management_report"
    | "statements"
    | "notes"
    | "signatures"
    | "agm"
    | "filing";
  message: string;
  remediation?: string;
}

export interface AnnualReportValidationResult {
  stage: AnnualReportValidationStage;
  ok: boolean;
  error_count: number;
  warning_count: number;
  issues: AnnualReportComplianceIssue[];
}

export interface AnnualReportVersionSummary {
  id: string;
  version_number: number;
  status:
    | "draft"
    | "ready_for_signature"
    | "signed"
    | "filed"
    | "registered"
    | "superseded";
  framework: AnnualReportFramework;
  content_hash: string;
  taxonomy_version: string | null;
  entry_point: string | null;
  finalized_at: string | null;
  created_at: string;
  digital_filing_eligible?: boolean;
  certificate_signer?: {
    first_name: string;
    last_name: string;
    role: string;
  } | null;
}
