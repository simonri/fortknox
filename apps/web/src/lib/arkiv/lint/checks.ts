/** Web copy of FindingKind from Accounted's src/lib/arkiv/lint/checks.ts; the checks run in the API (api.arkiv.lint.checks). */
export type FindingKind =
  | "settings_mismatch"
  | "agreement_ending"
  | "agreement_no_counterparty"
  | "agreement_duplicate"
  | "duplicate_document"
  | "document_stuck"
  | "document_expected";
