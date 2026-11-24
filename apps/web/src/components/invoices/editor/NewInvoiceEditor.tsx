"use client";

import { PortStub } from "@/lib/port-stub";
import type { InvoiceDocumentType } from "@/types";

/**
 * Stub of Accounted's src/components/invoices/editor/NewInvoiceEditor.tsx (invoicing.web.06): /invoices/new, the
 * one-screen editor for a new document, empty or copied from another invoice. The /invoices/new route
 * (invoicing.web.01) is its only caller; it throws until web.06 ports it. Props copied. Row:
 * docs/port/manifest/stubs/invoicing.csv.
 */
interface Props {
  /** Copy from this invoice (the detail page's "Kopiera"). */
  copyFromId: string | null;
  /** A received självfaktura ("Självfaktura" in the list's split button). */
  selfBilled: boolean;
  /** Preselected document type ("Ny offert", "Ny proformafaktura"). */
  documentType: InvoiceDocumentType | null;
}

export default function NewInvoiceEditor(_props: Props): never {
  throw new PortStub(
    "src/components/invoices/editor/NewInvoiceEditor.tsx:default",
  );
}
