// Port of Accounted's src/app/(dashboard)/invoices/new/page.tsx (invoicing.web.01); its loading.tsx is the route's
// pendingComponent (InvoiceEditorShellSkeleton). The Next server component read `searchParams`; here the page reads
// the same raw query string (lib/navigation/use-search-params) and keys the editor on it as Next's key did.

import { createFileRoute } from "@tanstack/react-router";
import { InvoiceEditorShellSkeleton } from "@/components/invoices/editor/InvoiceEditorShellSkeleton";
import NewInvoiceEditor from "@/components/invoices/editor/NewInvoiceEditor";
import { parseNewEditorParams } from "@/lib/invoices/editor/new-editor-params";
import { useSearchParams } from "@/lib/navigation/use-search-params";

export const Route = createFileRoute("/_app/invoices/new")({
  component: NewInvoicePage,
  pendingComponent: InvoiceEditorShellSkeleton,
});

/**
 * Ny faktura (and offert, proforma, följesedel, självfaktura, copy): the
 * one-screen editor, a full-bleed page (MainContainer) with a URL, a working
 * back button and reload safety. ?type= preselects the document type,
 * ?copy=<id> copies an invoice (lib/invoices/editor/new-editor-params.ts).
 */
function NewInvoicePage() {
  const { documentType, selfBilled, copyFromId } = parseNewEditorParams(
    useSearchParams(),
  );
  return (
    <NewInvoiceEditor
      key={`${copyFromId ?? ""}:${documentType ?? ""}:${selfBilled ? "self" : ""}`}
      copyFromId={copyFromId}
      selfBilled={selfBilled}
      documentType={documentType}
    />
  );
}
