/**
 * Oracle for src/lib/supplier-invoices/self-billing (ported early by purchasing.delta.10): the VAT summary and the file
 * name as they are, and renderSelfBillingPdfBuffer's PDF as base64, whose text record_purchasing_self_billing.py extracts
 * with pypdfium2. Nothing here is Accounted code beyond what it imports.
 */

import {
  type SelfBillingPdfItem,
  selfBillingVatSummary,
} from "@/lib/supplier-invoices/self-billing/pdf-template";
import {
  type RenderSelfBillingPdfInput,
  renderSelfBillingPdfBuffer,
  selfBillingPdfFilename,
} from "@/lib/supplier-invoices/self-billing/render";

export const vatSummary = (items: SelfBillingPdfItem[]) =>
  selfBillingVatSummary(items);

export const pdfFilename = (
  input: Parameters<typeof selfBillingPdfFilename>[0],
) => selfBillingPdfFilename(input);

export const renderPdf = async (input: RenderSelfBillingPdfInput) =>
  (await renderSelfBillingPdfBuffer(input)).toString("base64");
