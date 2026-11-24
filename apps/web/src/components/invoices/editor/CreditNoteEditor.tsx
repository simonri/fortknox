"use client";

import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/invoices/editor/CreditNoteEditor.tsx (invoicing.web.06): Kreditera, the credit
 * note of an issued invoice in the editor's two-pane shell. The /invoices/$id/credit route (invoicing.web.01) is its
 * only caller; it throws until web.06 ports it. Row: docs/port/manifest/stubs/invoicing.csv.
 */
export function CreditNoteEditor(_props: { invoiceId: string }): never {
  throw new PortStub(
    "src/components/invoices/editor/CreditNoteEditor.tsx:CreditNoteEditor",
  );
}
