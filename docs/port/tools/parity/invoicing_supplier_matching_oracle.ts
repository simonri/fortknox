/**
 * Oracle for invoicing.api.12: src/lib/invoices/supplier-invoice-matching.ts#findSupplierInvoiceMatch with the
 * matched invoice reduced to its id, so the fixture does not repeat every input row. Recorded by
 * record_invoicing_api12.py into invoicing/supplier_invoice_match.expected.json.gz; the Python port is
 * api.invoices.supplier_invoice_matching.find_supplier_invoice_match.
 */

import { findSupplierInvoiceMatch } from "@/lib/invoices/supplier-invoice-matching";

// eslint-disable-next-line @typescript-eslint/no-explicit-any
export function supplierMatch(transaction: any, invoices: any[]) {
  const match = findSupplierInvoiceMatch(transaction, invoices);
  if (!match) return null;
  return {
    id: match.supplierInvoice.id,
    confidence: match.confidence,
    matchMethod: match.matchMethod,
    ambiguous: match.ambiguous,
  };
}
