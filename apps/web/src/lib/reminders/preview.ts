// Web copy of Accounted's src/lib/reminders/preview.ts, in part: what GET /reminders/preview answers. The mail is rendered by the
// server (api.invoices.reminders_preview).
import type { ReminderDecision, ReminderLevel } from "./policy";

export interface ReminderPreview {
  invoiceId: string;
  invoiceNumber: string | null;
  /** The level shown: the one asked for, else the one a pick would send now (1 when it would send none). */
  level: ReminderLevel;
  /** What a pick of this invoice would do now: remind at a level, or skip and why. */
  decision: ReminderDecision;
  subject: string;
  html: string;
  /** Recipients of the real send. */
  to: string | null;
}
