"use client";

// Port of Accounted's src/app/(dashboard)/invoices/[id]/edit/page.tsx (invoicing.web.01); its loading.tsx is the
// route's pendingComponent (InvoiceEditorShellSkeleton). Fortknox: the supabase-js read is
// lib/invoices/detail-reads' fetchInvoiceWithRelations (GET /invoices/{id}), next/navigation's router is useAppRouter
// and next-intl is use-intl.

import { useToast } from "@fortknox/ui/hooks/use-toast";
import { createFileRoute } from "@tanstack/react-router";
import { useEffect, useState } from "react";
import { useTranslations } from "use-intl";
import { InvoiceEditorShellSkeleton } from "@/components/invoices/editor/InvoiceEditorShellSkeleton";
import InvoiceEditor, {
  type InvoiceForEdit,
} from "@/components/invoices/InvoiceEditor";
import { fetchInvoiceWithRelations } from "@/lib/invoices/detail-reads";
import { isEditableInvoiceDraft } from "@/lib/invoices/is-editable-draft";
import { useAppRouter } from "@/lib/navigation/app-router";
import type { InvoiceItem } from "@/types";

export const Route = createFileRoute("/_app/invoices/$id/edit")({
  component: EditInvoiceRoute,
  pendingComponent: InvoiceEditorShellSkeleton,
});

function EditInvoiceRoute() {
  const { id } = Route.useParams();
  return <EditInvoicePage id={id} />;
}

/**
 * Edit an existing DRAFT invoice. Loads the invoice + items, guards that it is
 * still an editable draft (no committed verifikat, not sent, not self-billed),
 * then hands it to the shared <InvoiceEditor> in edit mode: the same
 * one-screen layout as /invoices/new (full-bleed, MainContainer). The PATCH
 * route enforces the same guard server-side; this just avoids opening a dead
 * form.
 */
function EditInvoicePage({ id }: { id: string }) {
  const router = useAppRouter();
  const { toast } = useToast();
  const t = useTranslations("invoice_detail");

  const [invoice, setInvoice] = useState<InvoiceForEdit | null>(null);
  const [isLoading, setIsLoading] = useState(true);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      const { data, error } = await fetchInvoiceWithRelations(id);

      if (cancelled) return;

      if (error || !data) {
        toast({
          title: t("load_failed_title"),
          description: t("load_failed_description"),
          variant: "destructive",
        });
        router.replace("/invoices");
        return;
      }

      // Only drafts (no committed verifikat, not sent, not a received
      // self-billing document) may be edited: shared predicate, the same one
      // the PATCH route enforces server-side.
      const editable = isEditableInvoiceDraft(data);
      if (!editable) {
        toast({
          title: t("edit_not_allowed_title"),
          description: t("edit_not_allowed_description"),
          variant: "destructive",
        });
        router.replace(`/invoices/${id}`);
        return;
      }

      // The editor's field array expects items in display order.
      if (Array.isArray(data.items)) {
        data.items.sort(
          (a: InvoiceItem, b: InvoiceItem) => a.sort_order - b.sort_order,
        );
      }

      setInvoice(data as unknown as InvoiceForEdit);
      setIsLoading(false);
    })();
    return () => {
      cancelled = true;
    };
  }, [id]);

  if (isLoading || !invoice) {
    return <InvoiceEditorShellSkeleton />;
  }

  return <InvoiceEditor mode="edit" initial={invoice} />;
}
