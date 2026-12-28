// Web copy of Accounted's src/lib/reminders/dispatch.ts, in part: why a person's pick was not sent. The send is the server's
// (api.invoices.reminders_dispatch).
import type { ReminderSkipReason } from "./policy";

export type DispatchSkipReason =
  | ReminderSkipReason
  | "sending_off"
  | "company_inactive"
  | "reminders_off"
  | "changed"
  | "possible_payment"
  | "bank_not_fresh"
  | "already_sent";
