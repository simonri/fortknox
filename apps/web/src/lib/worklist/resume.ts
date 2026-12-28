/**
 * The types of Accounted's src/lib/worklist/resume.ts (agent.api.13) that the Fortsätt pane draws: in-progress work
 * derived from draft and mid-lifecycle state. The list itself is computed by the API.
 */

export type ResumeItemKind =
  | "journal_draft"
  | "invoice_draft"
  | "invoice_unsent"
  | "quote_unsent"
  | "quote_to_invoice"
  | "salary_run";

export type ResumeSalaryStatus = "draft" | "review" | "approved" | "paid";

export interface ResumeItem {
  kind: ResumeItemKind;
  /** Stable reference, e.g. 'invoice:<uuid>'. */
  ref: string;
  href: string;
  /** Free-text context: verifikat description, customer name, or period. */
  context: string | null;
  /** Document number (unsent invoices, quotes). */
  number?: string | null;
  amount?: number | null;
  currency?: string | null;
  salaryStatus?: ResumeSalaryStatus;
  /** Work whose own date has passed: an unsent invoice past its invoice date, a stale salary run. */
  late?: boolean;
  updated_at: string;
}
