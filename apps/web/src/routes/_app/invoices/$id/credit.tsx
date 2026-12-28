// Port of Accounted's src/app/(dashboard)/invoices/[id]/credit/page.tsx (invoicing.web.01); its loading.tsx is the
// route's pendingComponent (InvoiceEditorShellSkeleton).

import { createFileRoute } from "@tanstack/react-router";
import { CreditNoteEditor } from "@/components/invoices/editor/CreditNoteEditor";
import { InvoiceEditorShellSkeleton } from "@/components/invoices/editor/InvoiceEditorShellSkeleton";
import { useViewerRedirect } from "@/components/ui/viewer-lock";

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
  // A read-only member gets the invoice, never the credit note editor.
  const canWrite = useViewerRedirect(`/invoices/${id}`);
  if (!canWrite) return null;
  return <CreditNoteEditor invoiceId={id} />;
}
