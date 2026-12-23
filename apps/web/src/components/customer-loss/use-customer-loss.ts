import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/customer-loss/use-customer-loss.ts (invoicing.web.09, over GET
 * /invoices/{id}/customer-loss, invoicing.api.15). It answers null, Accounted's own answer when the view cannot be
 * read, in which the page shows nothing about a kundförlust.
 */

/** The fields of lib/customer-loss/view.ts CustomerLossView the invoice page and the note read. */
export interface CustomerLossView {
  menuVisible: boolean;
  invoiceStatus: string;
  reserve: number;
  recovery: {
    available: boolean;
    left: number;
    closing: number[];
    booked: boolean;
    caseOpen: boolean;
  } | null;
}

const NOT_READ: {
  view: CustomerLossView | null;
  refresh: () => Promise<void>;
} = { view: null, refresh: async () => {} };

export function useCustomerLoss(_invoiceId: string, _enabled: boolean) {
  markPortStub(
    "src/components/customer-loss/use-customer-loss.ts:useCustomerLoss",
  );
  return NOT_READ;
}
