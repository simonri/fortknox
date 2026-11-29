// Port of Accounted's src/app/(dashboard)/invoices/[id]/credit/page.tsx (invoicing.web.01); its loading.tsx is the
// route's pendingComponent (InvoiceEditorShellSkeleton).

import { createFileRoute } from "@tanstack/react-router";
import { CreditNoteEditor } from "@/components/invoices/editor/CreditNoteEditor";
import { InvoiceEditorShellSkeleton } from "@/components/invoices/editor/InvoiceEditorShellSkeleton";

export const Route = createFileRoute("/_app/invoices/$id/credit")({
  component: CreateCreditNotePage,
  pendingComponent: InvoiceEditorShellSkeleton,
});

/**
 * Kreditera: the credit note of an issued invoice, in the editor's two-pane
 * shell (components/invoices/editor/CreditNoteEditor.tsx).
 */
function CreateCreditNotePage() {
  const { id } = Route.useParams();
  return <CreditNoteEditor invoiceId={id} />;
}
