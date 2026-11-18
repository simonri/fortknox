import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/invoices/invoice-search.ts parseAmountTerm (invoicing.api.06), which the voucher picker's
 * search predicate (lib/reconciliation/voucher-search.ts, reconciliation.api.04) reads an amount term through.
 * Invoicing replaces it with the port. Row: docs/port/manifest/stubs/reconciliation.csv.
 */
export function parseAmountTerm(_term: string): number | null {
  throw new PortStub("src/lib/invoices/invoice-search.ts:parseAmountTerm");
}
