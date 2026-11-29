// Web copy of part of Accounted's src/lib/invoices/display.ts (invoicing.api.04), copied verbatim for the customer
// page's invoice list under EXECUTOR's web-copy rule (DECISIONS 2026-11-17 parties.web.01). The owner takes the copy
// over when its web side lands; invoicing.web.01 adds invoiceDisplayNumber and isTextLikeLine for the detail page.

export const INVOICE_NUMBER_DRAFT_LABEL = "(Utkast)";

export function invoiceNumberDisplay(value: string | null | undefined): string {
  return value ?? INVOICE_NUMBER_DRAFT_LABEL;
}

/**
 * The number to show for an invoice. Self-billing invoices we received carry
 * the counterparty's number in `external_invoice_number` (our own
 * `invoice_number` is null by design), so fall back to it before the draft
 * label.
 */
export function invoiceDisplayNumber(invoice: {
  invoice_number?: string | null;
  external_invoice_number?: string | null;
}): string {
  return (
    invoice.invoice_number ??
    invoice.external_invoice_number ??
    INVOICE_NUMBER_DRAFT_LABEL
  );
}

/**
 * True when an invoice line should render as a pure text row: description
 * only, no quantity/unit/price/amount columns. Explicit text rows
 * (line_type 'text') always qualify; so do product rows carrying no amounts
 * at all (quantity and unit price both zero/absent). Users write free-text
 * lines via the article picker's "Egen rad (fri text)" and leave antal/pris
 * at zero; printing "0 / 0,00 SEK / 0,00 SEK" on those is noise (issue #1053).
 */
export function isTextLikeLine(item: {
  line_type?: "product" | "text" | null;
  quantity?: number | null;
  unit_price?: number | null;
}): boolean {
  return item.line_type === "text" || (!item.quantity && !item.unit_price);
}
