// Web copy of part of Accounted's src/lib/invoices/display.ts (invoicing.api.04), copied verbatim for the customer
// page's invoice list under EXECUTOR's web-copy rule (DECISIONS 2026-11-17 parties.web.01). The owner takes the copy
// over when its web side lands.

export const INVOICE_NUMBER_DRAFT_LABEL = "(Utkast)";

export function invoiceNumberDisplay(value: string | null | undefined): string {
  return value ?? INVOICE_NUMBER_DRAFT_LABEL;
}
