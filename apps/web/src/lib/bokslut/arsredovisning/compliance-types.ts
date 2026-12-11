// Types-only stub of Accounted's src/lib/bokslut/arsredovisning/compliance-types.ts (closing.api.02): the
// AnnualReportVersionSummary the årsredovisning page (bookkeeping.web.02) and AnnualReportStudio's stub read, with the
// AnnualReportFramework alias it uses, and AnnualReportComplianceIssue for the page's workflow steps (bookkeeping.delta.01).
// Closing replaces it with its port. Row: docs/port/manifest/stubs/bookkeeping.csv.

import type { AccountingFramework } from "@/types";

export type AnnualReportFramework = AccountingFramework;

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
