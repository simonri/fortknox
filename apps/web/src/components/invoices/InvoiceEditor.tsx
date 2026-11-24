"use client";

import type { InvoiceCopyInitial } from "@/lib/invoices/copy-invoice";
import { PortStub } from "@/lib/port-stub";
import type { Invoice, InvoiceDocumentType, InvoiceItem } from "@/types";

/**
 * Stub of Accounted's src/components/invoices/InvoiceEditor.tsx (invoicing.web.04), the one-screen editor of
 * /invoices/new and /invoices/$id/edit. The route pages (invoicing.web.01) are its only callers; it throws until
 * web.04 ports it. InvoiceForEdit and InvoiceEditorProps are copied verbatim. Row:
 * docs/port/manifest/stubs/invoicing.csv.
 */
export type InvoiceForEdit = Invoice & { items: InvoiceItem[] };

// The one-screen editor (/invoices/new, /invoices/[id]/edit): the form on
// the left, the live PDF and email on the right, sent from the top bar
// through one confirm dialog. `create` starts empty, `copy` from another
// invoice, `edit` from an existing DRAFT (saved via PATCH; sending it is in
// the caret menu).
export type InvoiceEditorProps = (
  | { mode?: "create" }
  | { mode: "edit"; initial: InvoiceForEdit }
  | { mode: "copy"; initial: InvoiceCopyInitial }
) & {
  /** Open with the självfaktura tab preselected (the "Självfaktura" entry in
   *  the invoice list's split button). Create mode only. */
  initialSelfBilled?: boolean;
  /** Open with this document type preselected (the "Ny offert" entry in the
   *  invoice list's split button). Create mode only. */
  initialDocumentType?: InvoiceDocumentType;
};

export default function InvoiceEditor(
  _props: InvoiceEditorProps = { mode: "create" },
): never {
  throw new PortStub("src/components/invoices/InvoiceEditor.tsx:default");
}
