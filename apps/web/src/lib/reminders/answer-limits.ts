// Web copy of Accounted's src/lib/reminders/answer-limits.ts (the server's is api.invoices.reminder_answer).
import type { ReminderResponseType } from "@/types";

/** What a customer may answer to a reminder, and how long their note may be. */
export const REMINDER_ANSWER_ACTIONS = [
  "marked_paid",
  "disputed",
] as const satisfies readonly ReminderResponseType[];

/** Matches the invoice_reminders_response_note_length CHECK. */
export const REMINDER_ANSWER_NOTE_MAX = 1000;
