// Web copy of Accounted's src/lib/reminders/automatic.ts, in part: the state the turn-on sheet shows. The switch is the server's
// (api.invoices.reminders_automatic).

export interface AutomaticReminderState {
  /** Automatic sending is on. */
  on: boolean;
  since: string | null;
  /** The last CLEAN_BATCHES_FOR_AUTOMATIC batches were approved without changes. */
  eligible: boolean;
  /** Clean batches in a row, newest first, up to CLEAN_BATCHES_FOR_AUTOMATIC. */
  cleanStreak: number;
}
