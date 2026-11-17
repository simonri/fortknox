import { markPortStub, PortStub } from "@/lib/port-stub";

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

/**
 * Stub of luhnValidate, added by parties.web.01 for the web copy of lib/invariants/org-number.ts (normalizeOrgNumber,
 * which the customer and supplier forms' registry autofill keys on). Non-throwing: it answers false, so no typed org
 * number counts as valid and the forms make no registry lookup until purchasing ports the check. Row:
 * docs/port/manifest/stubs/parties.csv.
 */
export function luhnValidate(_number: string): boolean {
  markPortStub("src/lib/bankgiro/luhn.ts:luhnValidate");
  return false;
}
