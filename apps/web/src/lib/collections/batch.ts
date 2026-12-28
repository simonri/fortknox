// Web copy of Accounted's src/lib/collections/batch.ts: what the review dialog and the run's rows read. The stored params'
// schema, the skip reasons' codes and the removals are the server's (api.invoices.collections_batch).

export const COLLECTIONS_BATCH_TYPE = "collections_daily_batch" as const;

/**
 * open          a new handover of an overdue invoice
 * start         reminders on an invoice the provider only delivered (a watching case)
 * approve_step  the reminder or collection notice a case waits for approval of
 */
export const BATCH_ITEM_KINDS = ["open", "start", "approve_step"] as const;
export type BatchItemKind = (typeof BATCH_ITEM_KINDS)[number];

/** Why an overdue invoice is not in the batch. Each has a sentence (collections.batch_excluded_*). */
export const BATCH_EXCLUDED_REASONS = [
  /** The account the customer pays to was not synced in the last 24 hours (or none is connected). */
  "bank_stale",
  /** An unbooked incoming payment may be this invoice's. */
  "candidates",
  /** Created in an earlier system: only a person hands it over, from the invoice. */
  "imported",
  /** Fortknox cannot show the customer received the invoice. */
  "not_delivered",
  /** The customer answered a reminder (disputed or says paid). */
  "response",
  /** Below the company's minimum amount for collection. */
  "below_minimum",
  /** The customer is marked "Skicka aldrig till inkasso". */
  "customer_excluded",
  /** Any other requirement the invoice fails (block names it). */
  "ineligible",
] as const;
export type BatchExcludedReason = (typeof BATCH_EXCLUDED_REASONS)[number];

/**
 * Why an approved item was not sent. One reason per skip (collections.batch_skip_*):
 * the amount changed, a new payment or a stale bank, no longer eligible, the
 * provider did not answer, or an error of our own.
 */
export const BATCH_SKIP_REASONS = [
  "changed",
  "bank",
  "ineligible",
  "connector",
  "error",
] as const;
export type BatchSkipReason = (typeof BATCH_SKIP_REASONS)[number];

export interface BatchItem {
  kind: BatchItemKind;
  invoice_id: string;
  /** The open case for start and approve_step; null for open (its case id is derived at commit). */
  case_id: string | null;
  invoice_number: string | null;
  customer_name: string | null;
  due_date: string;
  /** What is still owed (the customer's share) when the batch was staged; a change skips the item. */
  remaining_amount: number;
  /** Where the provider begins (open, start); null for approve_step. */
  start_step: "reminder" | "collection" | null;
  /** The decision an approve_step item answers. */
  decision_kind: "approve_reminder" | "approve_collection_notice" | null;
  /** A reminder fee agreed for this invoice; null where it does not apply (approve_step). */
  reminder_fee_agreed: boolean | null;
  /** Only items whose bank check passed are staged. */
  bank_check: "pass";
}

export interface BatchExcluded {
  kind: BatchItemKind;
  invoice_id: string;
  invoice_number: string | null;
  customer_name: string | null;
  due_date: string | null;
  reason: BatchExcludedReason;
  /** The first failed requirement for reason 'ineligible' (an eligibility block code). */
  block: string | null;
}

export interface BatchSkip {
  invoice_id: string;
  kind: BatchItemKind;
  reason: BatchSkipReason;
  /** The refusal behind the reason (a structured-error code). */
  code: string;
}

export interface BatchCommitResult {
  batch_date: string;
  done: Array<{
    invoice_id: string;
    kind: BatchItemKind;
    case_id: string | null;
  }>;
  skipped: BatchSkip[];
  done_count: number;
  skipped_count: number;
}

/** One item an administrator took out of the batch before approving it (collection_batch_removals). */
export interface BatchRemoval {
  invoice_id: string;
  kind: BatchItemKind;
}

/** The word an administrator types to approve a batch (the dialog's typed confirmation). */
export const BATCH_CONFIRMATION_WORD = "skicka";

export function batchConfirmationMatches(typed: string): boolean {
  return typed.trim().toLocaleLowerCase("sv-SE") === BATCH_CONFIRMATION_WORD;
}
