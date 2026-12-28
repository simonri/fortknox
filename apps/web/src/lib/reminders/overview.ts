// Web copy of Accounted's src/lib/reminders/overview.ts, in part: what GET /reminders/overview answers. The reads are the server's
// (api.invoices.reminders_overview).
import type { AutomaticReminderState } from "./automatic";
import type { ReminderSchedule } from "./policy";

export interface PickableInvoice {
  invoice_id: string;
  invoice_number: string | null;
  customer_name: string | null;
  recipient: string;
  due_date: string;
  overdue_days: number;
  remaining_amount: number;
  currency: string;
}

/**
 * What the invoice list needs to choose between the offer, the status
 * control and nothing: flags and one count, a handful of queries, never the
 * pick list (loadReminderSummary).
 */
export interface ReminderSummary {
  /** The product switch (REMINDERS_SENDING_ENABLED): without it nothing can be turned on. */
  available: boolean;
  /** The company's reminders are on (and the product switch is). */
  enabled: boolean;
  enabledAt: string | null;
  /** A collections provider reminds this company's customers; our reminders stay off. */
  collectionsConnected: boolean;
  /**
   * Overdue invoices the sheet could offer to pick: in the summary one count
   * (countOfferableInvoices), in the full overview the pick list's length.
   */
  offerableCount: number;
}

export interface ReminderOverview extends ReminderSummary {
  schedule: ReminderSchedule;
  /** Issued invoices still owed past their due date. */
  overdueCount: number;
  /** Overdue invoices issued and delivered from Fortknox before reminders were on: remindable once, now. */
  pickable: PickableInvoice[];
  /** More overdue invoices than PICKABLE_SCAN_LIMIT were there to look at. */
  pickableTruncated: boolean;
  /** Automatic sending (phase 4): on, and whether it may be offered. */
  automatic: AutomaticReminderState;
}
