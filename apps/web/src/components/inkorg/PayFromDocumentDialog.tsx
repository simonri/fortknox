"use client";

import type { PayFromDocumentReading } from "@/lib/inkorg/pay-in-bank";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/inkorg/PayFromDocumentDialog.tsx (documents.web.02), with its props, for the
 * focus view (documents.web.01): "Jag betalar i banken" without Leverantörsfakturor. Its payee check reads
 * lib/payments/payee-change.ts, still banking's stub, so the dialog renders nothing and marks itself while open
 * until documents.web.02 replaces this file with the port. Row: docs/port/manifest/stubs/documents.csv.
 */
export function PayFromDocumentDialog(props: {
  open: boolean;
  reading: PayFromDocumentReading | null;
  /** The supplier card the reading matched (the item detail's matched_supplier_id). */
  matchedSupplierId: string | null;
  onClose: () => void;
  onDone: () => void;
}) {
  if (props.open) {
    markPortStub(
      "src/components/inkorg/PayFromDocumentDialog.tsx:PayFromDocumentDialog",
    );
  }
  return null;
}
