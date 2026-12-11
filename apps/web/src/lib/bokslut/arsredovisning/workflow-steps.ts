// Stub of Accounted's src/lib/bokslut/arsredovisning/workflow-steps.ts (closing.api.10) for the årsredovisning page
// (bookkeeping.delta.01): the step keys and next actions as owner values (RULINGS 1) and the types copied;
// isAgmRecorded and deriveAnnualReportWorkflow throw. Closing replaces it with its port. Row:
// docs/port/manifest/stubs/bookkeeping.csv.

import { PortStub } from "@/lib/port-stub";
import type {
  AnnualReportComplianceIssue,
  AnnualReportVersionSummary,
} from "./compliance-types";
import type { SignatureRequest } from "./signature-service";

export const ANNUAL_REPORT_STEP_KEYS = [
  "bokslut",
  "scope",
  "content",
  "board",
  "lock",
  "signatures",
  "agm",
  "filing",
] as const;

export type AnnualReportStepKey = (typeof ANNUAL_REPORT_STEP_KEYS)[number];

/** The one thing the user should do next; each maps to one button or link. */
export const ANNUAL_REPORT_NEXT_ACTIONS = [
  "close_year",
  "save_scope",
  "fix_company",
  "save_text",
  "fix_content",
  "confirm_content",
  "add_signer",
  "confirm_roster",
  "fix_blockers",
  "k3_draft_only",
  "lock_version",
  "register_signatures",
  "save_agm",
  "record_agm",
  "file",
] as const;

export type AnnualReportNextAction =
  (typeof ANNUAL_REPORT_NEXT_ACTIONS)[number];

export type AnnualReportStepDetail =
  | { kind: "none" }
  | { kind: "done" }
  | { kind: "errors"; count: number }
  | { kind: "unsaved" }
  /** Only versionsutkast exist: a review copy, nothing to sign yet. */
  | { kind: "draft"; number: number }
  | { kind: "version"; number: number }
  | { kind: "progress"; done: number; total: number }
  | { kind: "k3_draft_only" };

export interface AnnualReportStep {
  key: AnnualReportStepKey;
  state: "done" | "current" | "upcoming";
  detail: AnnualReportStepDetail;
}

export interface AnnualReportWorkflow {
  steps: AnnualReportStep[];
  /** Null once every step is done. */
  next: { step: AnnualReportStepKey; action: AnnualReportNextAction } | null;
}

export interface AnnualReportWorkflowInput {
  /** Closed here with a bokslut, or marked as closed in a previous program. */
  yearClosed: boolean;
  /** The compliance check's issues (any severity; only errors count). */
  issues: ReadonlyArray<
    Pick<AnnualReportComplianceIssue, "code" | "severity" | "section">
  >;
  signerRosterConfirmed: boolean;
  /** Edits in the texts, disclosures and notes that are not saved yet. */
  unsavedContent: boolean;
  /** Edits in the AGM fields that are not saved yet. */
  unsavedAgm: boolean;
  signers: ReadonlyArray<
    Pick<SignatureRequest, "status" | "annual_report_version_id">
  >;
  versions: ReadonlyArray<
    Pick<AnnualReportVersionSummary, "id" | "version_number" | "status">
  >;
  /** The saved AGM date and decision (see isAgmRecorded). */
  agmRecorded: boolean;
}

/**
 * The AGM is recorded once its date and its decision on the result are
 * saved; an alternative decision needs its text.
 */
export function isAgmRecorded(_fields: {
  agm_date: string | null | undefined;
  agm_disposition_outcome: string | null | undefined;
  agm_disposition_decision: string | null | undefined;
}): boolean {
  throw new PortStub(
    "src/lib/bokslut/arsredovisning/workflow-steps.ts:isAgmRecorded",
  );
}

export function deriveAnnualReportWorkflow(
  _input: AnnualReportWorkflowInput,
): AnnualReportWorkflow {
  throw new PortStub(
    "src/lib/bokslut/arsredovisning/workflow-steps.ts:deriveAnnualReportWorkflow",
  );
}
