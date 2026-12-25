"use client";

// Port of Accounted's src/components/supplier-invoices/UnderlagPreviewPane.tsx (purchasing.web.05, ported early by
// purchasing.delta.04). Fortknox: the inline proxy is on the API's origin and takes the bearer token, which a navigated
// tab cannot send, so the link is a button that opens the tab in the click and points it at the `?original=1` bytes as an object URL
// (as DocumentViewerPane does).

import { Button } from "@fortknox/ui/components/button";
import { useState } from "react";
import { useTranslations } from "use-intl";
import {
  ArrowTopRightOnSquareIcon,
  DocumentTextIcon,
} from "@/components/icons";
import {
  FocusDocumentPreview,
  useDocumentMeta,
} from "@/components/inkorg/FocusDocumentPreview";
import { EmptyState } from "@/components/ui/empty-state";
import { openDeferredTab } from "@/lib/browser/deferred-tab";
import { isUnpreviewableType } from "@/lib/documents/preview-kind";
import { apiFetch } from "@/lib/extensions/api-fetch";
import { cn } from "@/lib/utils";

/**
 * The underlag beside the supplier-invoice form, so supplier, amounts and
 * accounts are checked against the invoice itself. It is the preview the
 * inbox shows (FocusDocumentPreview: loading, could not be shown with a
 * retry, PDF, photo, mail HTML) as the dialog's one raised object, with the
 * way to the file in a new tab under it. A recorded type no viewer draws (a
 * spreadsheet, a Word file) says so and offers the file, instead of going to
 * the PDF plugin.
 */
export function UnderlagPreviewPane({
  documentId,
  className,
}: {
  documentId: string;
  className?: string;
}) {
  const t = useTranslations("supplier_invoice_editor");
  const tCommon = useTranslations("common");
  const [generation, setGeneration] = useState(0);
  const { meta, state } = useDocumentMeta(documentId, generation);
  const unsupported = state === "ready" && isUnpreviewableType(meta?.mime);
  // The file itself: the viewer shows a sized preview of a photo.
  const openFile = () => {
    const tab = openDeferredTab();
    if (tab.blocked) return;
    void (async () => {
      try {
        const res = await apiFetch(
          `/documents/${documentId}/inline?original=1`,
        );
        if (!res.ok) throw new Error(String(res.status));
        const url = URL.createObjectURL(await res.blob());
        if (!tab.navigate(url)) URL.revokeObjectURL(url);
        // The tab holds its own handle on the blob once it has loaded it; release ours after a while.
        else setTimeout(() => URL.revokeObjectURL(url), 60_000);
      } catch {
        tab.close();
      }
    })();
  };

  return (
    <div
      className={cn(
        "flex min-h-0 flex-col overflow-hidden rounded-lg bg-control shadow-raised",
        className,
      )}
    >
      {/* Always present, so a screen reader hears the line when loading starts. */}
      <span role="status" className="sr-only">
        {state === "loading" ? t("underlag_preview_loading") : null}
      </span>
      {unsupported ? (
        <div className="flex min-h-0 flex-1 px-6">
          <EmptyState
            icon={DocumentTextIcon}
            title={t("underlag_preview_unsupported")}
          >
            <Button variant="outline" size="toolbar" onClick={openFile}>
              {tCommon("open_in_new_tab")}
            </Button>
          </EmptyState>
        </div>
      ) : (
        <>
          <FocusDocumentPreview
            meta={meta}
            state={state}
            onRetry={() => setGeneration((n) => n + 1)}
            className="min-h-0 flex-1"
          />
          <div className="flex shrink-0 justify-end border-t-hairline px-3 py-2">
            <button
              type="button"
              onClick={openFile}
              className="inline-flex items-center gap-1 text-xs text-muted-foreground transition-colors duration-150 hover:text-foreground"
            >
              <ArrowTopRightOnSquareIcon
                className="h-3.5 w-3.5"
                aria-hidden="true"
              />
              {tCommon("open_in_new_tab")}
            </button>
          </div>
        </>
      )}
    </div>
  );
}
