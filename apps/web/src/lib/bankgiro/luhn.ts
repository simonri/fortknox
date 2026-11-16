import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/bankgiro/luhn.ts (purchasing.api.03) bankgiro/plusgiro checks and formatter, which the
 * settings payment-account form (InvoicePaymentAccountsSettings) and the web copy of lib/company/snapshot-bank.ts
 * (tenancy.web.01) call; purchasing replaces them with the port. Row: docs/port/manifest/stubs/tenancy.csv.
 */

export function validateBankgiroNumber(_input: string): boolean {
  throw new PortStub("src/lib/bankgiro/luhn.ts:validateBankgiroNumber");
}

export function formatBankgiroNumber(_input: string): string {
  throw new PortStub("src/lib/bankgiro/luhn.ts:formatBankgiroNumber");
}

export function validatePlusgiroNumber(_input: string): boolean {
  throw new PortStub("src/lib/bankgiro/luhn.ts:validatePlusgiroNumber");
}
