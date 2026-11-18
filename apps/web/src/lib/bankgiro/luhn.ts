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

// Web copy of luhnCheckDigit and luhnValidate, copied verbatim by parties.web.01 under EXECUTOR's web-copy rule
// (DECISIONS 2026-11-17 parties.web.01) for the web copy of lib/invariants/org-number.ts (normalizeOrgNumber, which
// the customer and supplier forms' registry autofill keys on). Purchasing takes them over with the rest of the file.

/**
 * Calculate the Luhn check digit for a string of digits.
 * Weights alternate 2,1 starting from the rightmost digit.
 */
export function luhnCheckDigit(digits: string): number {
  let sum = 0;
  for (let i = digits.length - 1; i >= 0; i--) {
    const posFromRight = digits.length - 1 - i;
    const weight = posFromRight % 2 === 0 ? 2 : 1;
    let product = Number.parseInt(digits[i], 10) * weight;
    if (product > 9) product -= 9;
    sum += product;
  }
  return (10 - (sum % 10)) % 10;
}

/**
 * Validate that the last digit of a number string is a correct Luhn check digit.
 */
export function luhnValidate(number: string): boolean {
  if (number.length < 2) return false;
  const payload = number.slice(0, -1);
  const checkDigit = Number.parseInt(number[number.length - 1], 10);
  return luhnCheckDigit(payload) === checkDigit;
}
