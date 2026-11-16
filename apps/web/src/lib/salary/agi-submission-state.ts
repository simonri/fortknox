/**
 * Typed stub of Accounted's src/lib/salary/agi-submission-state.ts (salary.api.02): the AgiSubmissionState type
 * useAgiSubmission (web_shell.web.03) returns, copied verbatim. Types only, nothing to throw; the salary module
 * replaces this file with the full port (the filing-state derivation) and closes its row in stubs/web_shell.csv.
 */

/**
 * Per-period submission state mirrored in extension_data under
 * `agi_submission_{period}`. Matches the status enum the Skatteverket
 * extension handlers write back.
 */
export interface AgiSubmissionState {
  status?:
    | "underlag_submitted" // POST /underlag returned an inlamningId
    | "underlag_rejected" // kontrollresultat surfaced stoppande fel
    | "awaiting_signing" // skapaGranskningsunderlag returned a link
    | "signed"; // kvittenser shows uuidKvittens for the period
  signeringslank?: string;
  kvittensnummer?: string;
  signeradAv?: string;
  signeradTid?: string;
  /**
   * The moment recorded as the filing time: Skatteverket's signeradTid, or
   * the reconciliation time when Skatteverket omitted it. Written by the
   * extension's status read from `agi_declarations.submitted_at`, the same
   * value that stamps `salary_runs.agi_submitted_at`.
   */
  submittedAt?: string;
  /**
   * True when `submittedAt` is our reconciliation-time upper bound rather
   * than Skatteverket's signing moment (signeradTid absent), so the UI can
   * label it as an estimate instead of as the legal signing time.
   */
  submittedAtEstimated?: boolean;
  /**
   * Where the record was read from: the in-flight `agi_submission_{period}`
   * cache, or the receipt on `agi_declarations` once the kvittens
   * reconciliation has deleted that cache (#1597).
   */
  source?: "cache" | "declaration";
  inlamningId?: number;
  tillstand?: string;
  meddelande?: string;
  /**
   * Salary run whose XML was posted to /underlag. Written by the extension's
   * `/agi/submit` handler and by the MCP submit path; the later
   * `awaiting_signing` / `signed` writes do not carry it, which is why the
   * fallbacks in `resolveRunAgiSubmission` exist.
   */
  salaryRunId?: string;
  /** ISO timestamp the submission record was last written by the extension. */
  updatedAt?: string;
}
