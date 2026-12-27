// Web copy of Accounted's src/lib/reminders/policy.ts, in part: the levels, the schedule, the skip reasons and a decision's shape. Deciding is
// the server's (api.invoices.reminders_policy).

export const REMINDER_LEVELS = [1, 2, 3] as const;
export type ReminderLevel = (typeof REMINDER_LEVELS)[number];

/** Days after the due date for level 1, 2 and 3 (the company_settings defaults). */
export const DEFAULT_REMINDER_DAYS = [15, 30, 45] as const;

export interface ReminderSchedule {
  /** Days after the due date for level 1, 2 and 3; strictly increasing, 1 to 365. */
  days: readonly [number, number, number];
}

/** Why an invoice gets no reminder today. Each is a sentence in the batch view (reminders.skip_*). */
export const REMINDER_SKIP_REASONS = [
  "not_invoice",
  "credited",
  "not_sent",
  "paid",
  "not_overdue",
  "collections",
  "customer_excluded",
  "autogiro",
  "no_email",
  "response",
  "in_flight",
  "send_failed",
  "undelivered",
  "earlier_reminders",
  "imported",
  "not_delivered",
  "before_enabled",
  "not_due",
  "complete",
] as const;
export type ReminderSkipReason = (typeof REMINDER_SKIP_REASONS)[number];

export type ReminderDecision =
  | { kind: "remind"; level: ReminderLevel }
  /** `nextOn` (YYYY-MM-DD) for not_due: the day the next level falls due. */
  | { kind: "skip"; reason: ReminderSkipReason; nextOn?: string };
