// Web copy of Accounted's src/lib/reminders/invoice-ladder.ts, in part: what GET /reminders/ladder answers. The decision is the
// server's (api.invoices.reminders_invoice_ladder).

export interface InvoiceReminderLadder {
  /** The company's reminders are on (and the product switch is). */
  on: boolean;
  /** The ladder reminds this invoice by itself. */
  follows: boolean;
  /** Days after the due date for level 1, 2 and 3. */
  days: readonly [number, number, number];
}
