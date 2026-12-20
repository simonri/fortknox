"use client";

// Port of Accounted's src/components/inkorg/FocusDocumentPreview.tsx (documents.web.01). Fortknox: next-intl is
// use-intl. The inline proxy is GET /documents/{id}/inline on the API's origin, which takes the bearer token an
// <object> or <img> src cannot send, so its bytes are read here and shown from an object URL (as the Underlag
// workspace's loadDocument does); that URL is also what "Öppna i full storlek" opens.

import { LateReveal, Skeleton } from "@fortknox/ui/components/skeleton";
import { useEffect, useState } from "react";
import { useTranslations } from "use-intl";
import { DocumentPreview } from "@/components/bookkeeping/DocumentPreview";
import { DocumentTextIcon } from "@/components/icons";
import { EmptyState, LoadError } from "@/components/ui/empty-state";
import { documentPreviewKind } from "@/lib/documents/preview-kind";
import { apiFetch } from "@/lib/extensions/api-fetch";
import { cn } from "@/lib/utils";

// The same budget as the workspace's document read: one indexed lookup plus a sign call.
const DOCUMENT_FETCH_TIMEOUT_MS = 15_000;

export interface DocumentMeta {
  url: string;
  mime: string | null;
}

type MetaState = { key: string; meta: DocumentMeta | null; failed: boolean };

/**
 * The item's document, read once per document and generation: its type
 * decides how it is shown, and the same-origin inline proxy is what the
 * browser loads (a signed Storage URL is served as an attachment, which a
 * browser refuses to frame).
 */
export function useDocumentMeta(
  documentId: string | null,
  generation = 0,
): {
  meta: DocumentMeta | null;
  state: "none" | "loading" | "ready" | "error";
} {
  const key = documentId ? `${documentId}:${generation}` : null;
  const [answer, setAnswer] = useState<MetaState | null>(null);

  useEffect(() => {
    if (!documentId || !key) return;
    let cancelled = false;
    let objectUrl: string | null = null;
    (async () => {
      try {
        const res = await apiFetch(`/documents/${documentId}`, {
          method: "GET",
          signal: AbortSignal.timeout(DOCUMENT_FETCH_TIMEOUT_MS),
        });
        if (!res.ok) throw new Error(String(res.status));
        const json = (await res.json()) as {
          data?: { mime_type?: string | null };
        };
        const inline = await apiFetch(`/documents/${documentId}/inline`, {
          signal: AbortSignal.timeout(DOCUMENT_FETCH_TIMEOUT_MS),
        });
        if (!inline.ok) throw new Error(String(inline.status));
        const blob = await inline.blob();
        if (cancelled) return;
        objectUrl = URL.createObjectURL(blob);
        setAnswer({
          key,
          meta: { url: objectUrl, mime: json.data?.mime_type ?? null },
          failed: false,
        });
      } catch {
        if (!cancelled) setAnswer({ key, meta: null, failed: true });
      }
    })();
    return () => {
      cancelled = true;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [documentId, key]);

  if (!key) return { meta: null, state: "none" };
  if (!answer || answer.key !== key) return { meta: null, state: "loading" };
  return answer.failed
    ? { meta: null, state: "error" }
    : { meta: answer.meta, state: "ready" };
}

/**
 * The document large: the preview the Underlag workspace shows
 * (components/bookkeeping/DocumentPreview), in the four states it can be
 * in. A failed read says the document could not be shown, never that there
 * is none: the row points at a stored document (BFL 7 kap).
 */
export function FocusDocumentPreview({
  meta,
  state,
  onRetry,
  className,
  paper = false,
}: {
  meta: DocumentMeta | null;
  state: "none" | "loading" | "ready" | "error";
  onRetry: () => void;
  className?: string;
  /** A sheet of paper on the desk: white in both themes, lifted by the soft shadow token. */
  paper?: boolean;
}) {
  const t = useTranslations("inbox_workspace");
  const tInk = useTranslations("inkorg");
  const frame = cn("flex w-full overflow-hidden", className);
  // Only a shown document is paper; the empty and failed states stay the page's own surface.
  const sheet = cn(frame, paper && "bg-white shadow-[var(--shadow-lg)]");

  if (state === "loading") {
    return (
      <LateReveal className={cn("flex w-full", className)}>
        <Skeleton className="w-full rounded-lg" />
      </LateReveal>
    );
  }
  // The frame's empty and failed states sit where the page would start, like a list's.
  if (state === "none") {
    return (
      <div className={cn(frame, "px-6")}>
        <EmptyState icon={DocumentTextIcon} title={tInk("no_document")} />
      </div>
    );
  }
  if (state === "error" || !meta) {
    return (
      <div className={cn(frame, "px-6")}>
        <LoadError title={t("document_load_failed")} onRetry={onRetry} />
      </div>
    );
  }

  const kind = documentPreviewKind(meta.mime) ?? "pdf";
  const fallback = (
    <a
      href={meta.url}
      target="_blank"
      rel="noopener noreferrer"
      className="block p-4 text-[13px] text-muted-foreground underline"
    >
      {t("open_in_new_tab")}
    </a>
  );
  return kind === "image" ? (
    <div className={cn(sheet, "items-start justify-center")}>
      <DocumentPreview
        src={meta.url}
        kind={kind}
        label={tInk("document_label")}
        fallback={fallback}
        imageClassName="block h-auto max-h-full w-auto max-w-full object-contain"
      />
    </div>
  ) : (
    <div className={sheet}>
      {/* The page as a sheet: Chrome's viewer drops its toolbar and thumbnails
          and fits the page's width; "Öppna i full storlek" keeps the full viewer. */}
      <DocumentPreview
        src={
          kind === "pdf"
            ? `${meta.url}#toolbar=0&navpanes=0&view=FitH`
            : meta.url
        }
        kind={kind}
        label={tInk("document_label")}
        fallback={fallback}
        className="h-full w-full border-0"
      />
    </div>
  );
}
