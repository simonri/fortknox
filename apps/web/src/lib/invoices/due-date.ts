// Fortknox: web copy of invoiceTermsFor from Accounted's src/lib/invoices/due-date.ts (invoicing.api.23), copied by parties.delta.01 for the customer and supplier pages.
function isWholeDays(value: unknown): value is number {
  return typeof value === "number" && Number.isInteger(value) && value >= 0;
}

/**
 * The payment terms of a customer invoice: the customer's, then the company
 * default, then 30. 0 on the card is betalning direkt (#2070), a choice, not
 * "unset". The company setting takes no 0: its form stores 30 for one.
 */
export function invoiceTermsFor(
  customerTerms: unknown,
  companyDefault: unknown,
): number {
  if (isWholeDays(customerTerms)) return customerTerms;
  return isWholeDays(companyDefault) && companyDefault > 0
    ? companyDefault
    : 30;
}
