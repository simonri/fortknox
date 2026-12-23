import { markPortStub } from "@/lib/port-stub";

/** lib/reminders/invoice-ladder.ts InvoiceReminderLadder. */
export interface InvoiceReminderLadder {
  /** The company's reminders are on (and the product switch is). */
  on: boolean;
  /** The ladder reminds this invoice by itself. */
  follows: boolean;
  /** Days after the due date for level 1, 2 and 3. */
  days: readonly [number, number, number];
}

/**
 * Stub of Accounted's src/components/reminders/use-invoice-reminder-ladder.ts (invoicing.web.11, over GET
 * /reminders/ladder). It answers null, "not known": the page then promises no schedule.
 */
export function useInvoiceReminderLadder(
  _invoiceId: string,
  _enabled: boolean,
  _version: number,
): InvoiceReminderLadder | null {
  markPortStub(
    "src/components/reminders/use-invoice-reminder-ladder.ts:useInvoiceReminderLadder",
  );
  return null;
}
