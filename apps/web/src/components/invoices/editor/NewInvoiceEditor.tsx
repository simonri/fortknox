"use client";

// Port of Accounted's src/components/invoices/editor/NewInvoiceEditor.tsx (invoicing.web.06, ported early by
// invoicing.web.04 with the editor it mounts). Fortknox: the two supabase-js copy-source reads (the invoice by id and
// company, its lines by invoice_id) are GET /invoices/{id} (lib/invoices/detail-reads' fetchInvoiceWithRelations,
// which embeds the lines; DECISIONS invoicing.web.03), and next-intl is use-intl.

import { useEffect, useState } from "react";
import { useTranslations } from "use-intl";
import { ExclamationTriangleIcon } from "@/components/icons";
import { InvoiceEditorShellSkeleton } from "@/components/invoices/editor/InvoiceEditorShellSkeleton";
import InvoiceEditor from "@/components/invoices/InvoiceEditor";
import { EmptyState } from "@/components/ui/empty-state";
import { useViewerRedirect } from "@/components/ui/viewer-lock";
import { useCompany } from "@/contexts/CompanyContext";
import {
  buildInvoiceCopyInitial,
  canCopyInvoice,
  type InvoiceCopyInitial,
  type InvoiceCopySource,
} from "@/lib/invoices/copy-invoice";
import { fetchInvoiceWithRelations } from "@/lib/invoices/detail-reads";
import type { InvoiceDocumentType } from "@/types";

interface Props {
  /** Copy from this invoice (the detail page's "Kopiera"). */
  copyFromId: string | null;
  /** A received självfaktura ("Självfaktura" in the list's split button). */
  selfBilled: boolean;
  /** Preselected document type ("Ny offert", "Ny proformafaktura"). */
  documentType: InvoiceDocumentType | null;
}

/**
 * /invoices/new: the one-screen editor for a new document, empty or copied
 * from another invoice. It replaced the list's "Ny faktura" dialog; the copy
 * source is loaded here before the editor mounts with it.
 */
export default function NewInvoiceEditor({
  copyFromId,
  selfBilled,
  documentType,
}: Props) {
  const t = useTranslations("invoice_editor");
  const { company } = useCompany();
  const canWrite = useViewerRedirect(
    documentType === "quote" ? "/quotes" : "/invoices",
  );
  const [copyLoad, setCopyLoad] = useState<{
    sourceId: string | null;
    initial: InvoiceCopyInitial | null;
    failed: boolean;
  }>({ sourceId: null, initial: null, failed: false });

  useEffect(() => {
    if (!copyFromId) return;
    if (!company?.id) return;

    let cancelled = false;

    const loadCopySource = async () => {
      const { data, error } = await fetchInvoiceWithRelations(copyFromId);

      if (cancelled) return;
      const source = data ? { ...data, items: data.items ?? [] } : null;
      if (error || !source || !canCopyInvoice(source)) {
        setCopyLoad({ sourceId: copyFromId, initial: null, failed: true });
        return;
      }
      setCopyLoad({
        sourceId: copyFromId,
        initial: buildInvoiceCopyInitial(source as InvoiceCopySource),
        failed: false,
      });
    };

    void loadCopySource();

    return () => {
      cancelled = true;
    };
  }, [company?.id, copyFromId]);

  // A read-only member gets the list, never the editor.
  if (!canWrite) return null;

  if (copyFromId) {
    const copyInitial =
      copyLoad.sourceId === copyFromId ? copyLoad.initial : null;
    const copyLoadFailed = copyLoad.sourceId === copyFromId && copyLoad.failed;
    if (copyLoadFailed) {
      // Full-bleed route: the editor owns its padding, so the state brings the
      // gutter. No retry: the source is gone or cannot be a template.
      return (
        <div className="px-4 pt-4 md:px-6">
          <EmptyState
            tone="error"
            icon={ExclamationTriangleIcon}
            title={t("copy_load_failed_title")}
            description={t("copy_load_failed_description")}
            secondaryActionLabel={t("back")}
            secondaryActionHref="/invoices"
          />
        </div>
      );
    }
    if (!copyInitial) return <InvoiceEditorShellSkeleton />;
    return <InvoiceEditor key={copyFromId} mode="copy" initial={copyInitial} />;
  }

  return (
    <InvoiceEditor
      mode="create"
      initialSelfBilled={selfBilled}
      initialDocumentType={documentType ?? undefined}
    />
  );
}
