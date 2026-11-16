import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/invoices/editor/preview-request.ts (invoicing.api.05) readPdfPreviewMeta, which the
 * settings invoice preview (InvoicePreviewCard, tenancy.web.01) reads off the preview-pdf response; invoicing replaces
 * it with the port. Row: docs/port/manifest/stubs/tenancy.csv.
 */

/** What the preview-pdf response headers say about the render. */
export interface PdfPreviewMeta {
  pageCount: number | null;
  /** X-Invoice-Qr: bank_app, swish, payment_link, or none:<reason>. */
  qr: string | null;
  /** X-Invoice-Missing: customer, rows, payee. */
  missing: string[];
  /** X-Invoice-Exchange-Rate on a foreign currency (preliminary on a draft). */
  exchangeRate: number | null;
  /** X-Invoice-Exchange-Rate-Date: the Riksbank date of that rate. */
  exchangeRateDate: string | null;
}

export function readPdfPreviewMeta(_headers: {
  get(name: string): string | null;
}): PdfPreviewMeta {
  throw new PortStub(
    "src/lib/invoices/editor/preview-request.ts:readPdfPreviewMeta",
  );
}
