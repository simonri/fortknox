/**
 * Oracle for invoicing.api.01's invoice PDF: renderInvoicePdfBuffer (src/lib/invoices/render-invoice-pdf.ts) over a
 * seeded {invoice, customer, items, company, options} case, returned as the PDF in base64 with the resolved QR code
 * (describeInvoicePaymentQr) and the page count. Companies carry no logo or a data: logo, so nothing is fetched.
 * Recorded by record_invoicing_pdf.py into invoicing/invoice_pdf.expected.json.gz; the Python side extracts the text
 * of both PDFs with pypdfium2 and compares it (tests/parity/invoicing/test_parity_invoice_pdf.py).
 */

import { describeInvoicePaymentQr } from "@/lib/invoices/payment-qr";
import {
  DESCRIPTION_COLUMN_PT,
  estimateLines,
  FULL_WIDTH_BOX_PT,
  splitParagraphs,
  wrapDescriptionWords,
  wrapFullWidthWords,
} from "@/lib/invoices/pdf/text-fit";
import { renderInvoicePdfBuffer } from "@/lib/invoices/render-invoice-pdf";

/** text-fit.ts over one text: the line estimate in both budgets, the paragraphs and every word's wrap parts. */
export function textFit(text: string) {
  const words = text.split(/\s+/).filter((w) => w.length > 0);
  return {
    linesDescription: estimateLines(text, DESCRIPTION_COLUMN_PT),
    linesFull: estimateLines(text, FULL_WIDTH_BOX_PT),
    paragraphs: splitParagraphs(text),
    wrapDescription: words.map((w) => wrapDescriptionWords(w)),
    wrapFull: words.map((w) => wrapFullWidthWords(w)),
  };
}

export async function renderInvoicePdfCase(input: {
  invoice: Parameters<typeof renderInvoicePdfBuffer>[0]["invoice"];
  customer: Parameters<typeof renderInvoicePdfBuffer>[0]["customer"];
  items: Parameters<typeof renderInvoicePdfBuffer>[0]["items"];
  company: Parameters<typeof renderInvoicePdfBuffer>[0]["company"];
  originalInvoiceNumber?: string;
  isPreview?: boolean;
  language?: "sv" | "en";
  paymentAccountRequired?: boolean;
}) {
  try {
    const rendered = await renderInvoicePdfBuffer(input);
    return {
      pdf: rendered.buffer.toString("base64"),
      qr: describeInvoicePaymentQr(rendered.paymentQr),
      pageCount: rendered.pageCount,
    };
  } catch (err) {
    return {
      error: err instanceof Error ? `${err.name}: ${err.message}` : String(err),
    };
  }
}
