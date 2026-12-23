import type { ReactNode } from "react";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/payments/SupplierPayeeAlertLine.tsx (banking.web.11): the supplier invoice page's
 * sentence about bank details that hold the invoice's payment back. It renders nothing, which is what the original
 * renders when it cannot read GET /supplier-invoices/{id}/payee (advice on the page, never a gate there).
 */
export function SupplierPayeeAlertLine(_props: {
  supplierInvoiceId: string;
}): ReactNode {
  markPortStub(
    "src/components/payments/SupplierPayeeAlertLine.tsx:SupplierPayeeAlertLine",
  );
  return null;
}
