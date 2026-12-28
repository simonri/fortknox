// Web copy of Accounted's src/lib/reminders/batch.ts: what the review dialog and the run's rows read. The stored params' schema,
// the title and the send are the server's (api.invoices.reminders_batch).

export const REMINDER_BATCH_TYPE = "reminder_daily_batch" as const;

/** The item kind on collection_batch_removals, the table both daily batches take items out through. */
export const REMINDER_BATCH_ITEM_KIND = "reminder" as const;

/**
 * The bank check when the batch was gathered. fresh: the account the
 * customer pays to synced within 24 hours and shows nothing that could be
 * this payment. stale or no_bank: nobody can tell, so the item goes out only
 * because the approver saw this and sent it anyway (never automatic).
 */
export const REMINDER_BATCH_BANK_STATES = [
  "fresh",
  "stale",
  "no_bank",
] as const;
export type ReminderBatchBankState =
  (typeof REMINDER_BATCH_BANK_STATES)[number];

/**
 * Overdue invoices on the ladder that get no reminder today and need a
 * person, each with a sentence in the review (reminders.batch_excluded_*).
 * Invoices that never join the ladder by themselves (imported, issued before
 * reminders were turned on) are not listed: a person reminds those from the
 * invoice.
 */
export const REMINDER_BATCH_EXCLUDED_REASONS = [
  /** An unbooked incoming payment may be this invoice's: match it. */
  "possible_payment",
  /** The customer answered a reminder ("Jag har betalat" or "Något stämmer inte"). */
  "response",
  /** A reminder bounced or was reported as spam. */
  "undelivered",
  /**
   * Nobody knows whether a reminder went out: no answer from the provider,
   * or a send interrupted before it was recorded (swept, gather.ts). A send
   * the provider refused is tried again instead.
   */
  "send_failed",
  /** Reminded by the old sender (before 2026-10): a person decides what comes next. */
  "earlier_reminders",
  /** The customer has no email address to remind. */
  "no_email",
  /** Fortknox cannot show the customer received the invoice. */
  "not_delivered",
  /** All three reminders went out and the invoice is still owed. */
  "complete",
] as const;
export type ReminderBatchExcludedReason =
  (typeof REMINDER_BATCH_EXCLUDED_REASONS)[number];

/** Why an approved item was not sent (reminders.batch_skip_*). */
export const REMINDER_BATCH_SKIP_REASONS = [
  "changed",
  "paid",
  "bank",
  "failed",
  "error",
] as const;
export type ReminderBatchSkipReason =
  (typeof REMINDER_BATCH_SKIP_REASONS)[number];

export interface ReminderBatchItem {
  kind: typeof REMINDER_BATCH_ITEM_KIND;
  invoice_id: string;
  invoice_number: string | null;
  customer_name: string | null;
  /** The customer's invoice address the reminder goes to (copies per the invoice settings come on top). */
  recipient: string;
  due_date: string;
  level: 1 | 2 | 3;
  /** What was left to pay when the batch was staged, in `currency`. */
  remaining_amount: number;
  currency: string;
  bank: ReminderBatchBankState;
}

export interface ReminderBatchExcluded {
  invoice_id: string;
  invoice_number: string | null;
  customer_name: string | null;
  due_date: string;
  reason: ReminderBatchExcludedReason;
}

export interface ReminderBatchParams {
  /** The day the batch was gathered (Europe/Stockholm). */
  batch_date: string;
  items: ReminderBatchItem[];
  excluded: ReminderBatchExcluded[];
}

export interface ReminderBatchSkip {
  invoice_id: string;
  reason: ReminderBatchSkipReason;
  /** The dispatch outcome behind it (a skip reason or a channel error code). */
  code: string;
}

export interface ReminderBatchCommitResult {
  batch_date: string;
  sent: Array<{ invoice_id: string; level: 1 | 2 | 3; reminder_id: string }>;
  skipped: ReminderBatchSkip[];
  sent_count: number;
  skipped_count: number;
}

/** The staged items less the ones a person took out before approving (collection_batch_removals). */
export function remainingReminderItems(
  params: Pick<ReminderBatchParams, "items">,
  removedInvoiceIds: readonly string[],
): ReminderBatchItem[] {
  const out = new Set(removedInvoiceIds);
  return params.items.filter((item) => !out.has(item.invoice_id));
}
