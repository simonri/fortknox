import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/payments/swish.ts (banking.api.06) normaliseSwish and isValidSwish, which the settings
 * payment-account form (InvoicePaymentAccountsSettings, tenancy.web.01) validates with on save; banking replaces them
 * with the port. Row: docs/port/manifest/stubs/tenancy.csv.
 */

export function normaliseSwish(_value: string | null | undefined): string {
  throw new PortStub("src/lib/payments/swish.ts:normaliseSwish");
}

export function isValidSwish(_normalised: string): boolean {
  throw new PortStub("src/lib/payments/swish.ts:isValidSwish");
}
