import { markPortStub } from "@/lib/port-stub";
import type { InvoiceReminderLadder } from "@/lib/reminders/invoice-ladder";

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
