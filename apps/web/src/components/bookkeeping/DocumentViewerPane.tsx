"use client";

import { LateReveal, Skeleton } from "@fortknox/ui/components/skeleton";
import { type MouseEvent, useEffect, useState } from "react";
import { useTranslations } from "use-intl";
import { DocumentPreview } from "@/components/bookkeeping/DocumentPreview";
import {
  ArrowTopRightOnSquareIcon,
  DocumentTextIcon,
} from "@/components/icons";
import { openDeferredTab } from "@/lib/browser/deferred-tab";
import { useInlineDocument } from "@/lib/documents/inline-object-url";
import { documentPreviewKind } from "@/lib/documents/preview-kind";
import { apiFetch } from "@/lib/extensions/api-fetch";
import { cn } from "@/lib/utils";

/**
 * Side-by-side document viewer used while booking manually, so the user can
 * read the figures off a receipt/invoice while filling in the journal entry.
 *
 * Renders by document id through the same-origin inline proxy
 * (/api/documents/:id/inline), with the shared DocumentPreview body.
 *
 * Unlike AttachmentPreviewSheet this is keyed off a document id, not a
 * journal_entry_id: during manual booking the entry does not exist yet.
 *
 * Fortknox: the inline proxy is GET /documents/{id}/inline on the API's origin and takes the bearer token, which an
 * <object>/<img>/<a> cannot send. The preview reads the bytes with apiFetch into an object URL (useInlineDocument,
 * the bookkeeping.web.01 precedent) and shows the skeleton until they are in; a refused or failed read shows the
 * DocumentPreview fallback, which is what Accounted's <object> rendered when its data did not load. Without a
 * downloadUrl, "open in new tab" opens the tab in the click and points it at the `?original=1` bytes as an object
 * URL (the DocumentViewButton precedent).
 */

interface DocumentViewerPaneProps {
  /** Document id. Bytes are served via the same-origin inline proxy. */
  documentId?: string | null;
  /** Pre-known mime type. When omitted it's fetched from /api/documents/:id. */
  mime?: string | null;
  /** Pre-known signed URL for the "open in new tab" link. Optional. */
  downloadUrl?: string | null;
  /** Optional filename: used for mime sniffing on legacy/octet-stream files. */
  fileName?: string | null;
  /** Open a PDF at this page (1-based): the browser plugin honours #page=N. */
  page?: number | null;
  className?: string;
}

export default function DocumentViewerPane({
  documentId,
  mime: mimeProp = null,
  downloadUrl: downloadUrlProp = null,
  fileName = null,
  page = null,
  className,
}: DocumentViewerPaneProps) {
  const t = useTranslations("document_viewer");
  // Fetched metadata is tagged with the document id it belongs to, so a stale
  // response for a previously-shown document is ignored rather than flashed.
  const [fetched, setFetched] = useState<{
    id: string;
    mime: string | null;
    url: string | null;
  } | null>(null);

  // Resolve mime / download_url from the documents API only when the caller did
  // not supply a mime (e.g. a pre-linked transaction document). When a mime is
  // provided (fresh upload, inbox preview) we skip the round-trip entirely.
  // setState happens only inside the async callbacks: never synchronously in
  // the effect body: to avoid cascading renders (react-hooks/set-state-in-effect).
  useEffect(() => {
    if (!documentId || mimeProp) return;
    let cancelled = false;
    apiFetch(`/documents/${documentId}`)
      .then((r) => (r.ok ? r.json() : null))
      .then((body) => {
        if (cancelled) return;
        setFetched({
          id: documentId,
          mime: body?.data?.mime_type ?? null,
          url: body?.data?.download_url ?? null,
        });
      })
      .catch(() => {
        // preview is best-effort: record an empty result so we stop "loading"
        if (!cancelled) setFetched({ id: documentId, mime: null, url: null });
      });
    return () => {
      cancelled = true;
    };
  }, [documentId, mimeProp]);

  const fetchedForThis = fetched?.id === documentId ? fetched : null;
  const mime = mimeProp ?? fetchedForThis?.mime ?? null;
  const downloadUrl = downloadUrlProp ?? fetchedForThis?.url ?? null;
  const loadingMeta = !!documentId && !mimeProp && !fetchedForThis;
  const kind = documentPreviewKind(mime, fileName);
  const previewable = kind === "pdf" || kind === "image";

  const inline = useInlineDocument(
    documentId && !loadingMeta && previewable ? documentId : null,
  );

  if (!documentId) {
    return (
      <div
        className={cn(
          "flex h-full w-full items-center justify-center rounded-lg text-sm text-muted-foreground bg-control shadow-raised",
          className,
        )}
      >
        <DocumentTextIcon className="mr-2 h-5 w-5" />
        {t("empty")}
      </div>
    );
  }

  const inlineSrc = inline.url
    ? `${inline.url}${page && page > 1 ? `#page=${page}` : ""}`
    : null;
  const loadingBytes = !inline.url && !inline.failed;
  const label = fileName ?? t("header_label");

  // The pane shows a sized preview of a photo; a new tab opens the file itself, from the same origin.
  const openOriginal = (e: MouseEvent<HTMLAnchorElement>) => {
    if (downloadUrl) return;
    e.preventDefault();
    const tab = openDeferredTab();
    if (tab.blocked) return;
    void (async () => {
      try {
        const res = await apiFetch(
          `/documents/${documentId}/inline?original=1`,
        );
        const url = URL.createObjectURL(await res.blob());
        if (!tab.navigate(url)) URL.revokeObjectURL(url);
        // The tab holds its own handle on the blob once it has loaded it; release ours after a while.
        else setTimeout(() => URL.revokeObjectURL(url), 60_000);
      } catch {
        tab.close();
      }
    })();
  };
  const newTabHref = downloadUrl ?? "#";

  const openInNewTab = (linkClassName: string, withIcon: boolean) => (
    <a
      href={newTabHref}
      target="_blank"
      rel="noopener noreferrer"
      onClick={openOriginal}
      className={linkClassName}
    >
      {withIcon && <ArrowTopRightOnSquareIcon className="h-3.5 w-3.5" />}
      {t("open_in_new_tab")}
    </a>
  );

  return (
    <div
      className={cn(
        "flex h-full w-full flex-col overflow-hidden",
        className,
      )}
    >
      <div className="flex shrink-0 items-center justify-between gap-2 border-b px-3 py-1.5">
        <span className="truncate text-xs text-muted-foreground">
          {fileName ?? t("header_label")}
        </span>
        {openInNewTab(
          "inline-flex shrink-0 items-center gap-1 text-xs text-muted-foreground transition-colors duration-150 hover:text-foreground",
          true,
        )}
      </div>

      <div className="min-h-0 flex-1 overflow-auto bg-background">
        {loadingMeta || (previewable && loadingBytes) ? (
          <LateReveal className="p-3">
            <Skeleton className="h-full min-h-[40vh] w-full" />
          </LateReveal>
        ) : previewable && inlineSrc ? (
          <DocumentPreview
            src={inlineSrc}
            kind={kind}
            label={label}
            className="h-full w-full"
            imageClassName="mx-auto max-w-full object-contain"
            fallback={
              <div className="flex h-full w-full items-center justify-center p-4 text-center text-sm text-muted-foreground">
                {t("not_previewable")}
                {": "}
                {openInNewTab("ml-1 underline", false)}
              </div>
            }
          />
        ) : (
          <div className="flex h-full w-full flex-col items-center justify-center gap-2 p-4 text-center text-sm text-muted-foreground">
            <DocumentTextIcon className="h-6 w-6" />
            <span>{t("not_previewable")}</span>
            {openInNewTab("underline", false)}
          </div>
        )}
      </div>
    </div>
  );
}
