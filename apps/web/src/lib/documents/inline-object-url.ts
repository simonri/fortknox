import { useEffect, useState } from "react";
import { apiFetch } from "@/lib/extensions/api-fetch";

/**
 * The bytes of GET /documents/{id}/inline as an object URL, for the previews Accounted pointed straight at its
 * same-origin proxy (`<img src="/api/documents/{id}/inline">`, `<object data=...>`). Fortknox's proxy is on the API's
 * origin and takes the bearer token, which an `<img>`/`<object>`/`<a>` cannot send, so the bytes are read with
 * apiFetch and shown from a blob URL (the InvoiceInboxWorkspace precedent, integrations_core.web.04). Null while the
 * read is in flight, when it fails, and for a null id; the previous URL is revoked when the id changes or the
 * component unmounts.
 */
export function useInlineDocumentUrl(
  documentId: string | null | undefined,
): string | null {
  return useInlineDocument(documentId).url;
}

/**
 * useInlineDocumentUrl with the read's outcome: `failed` is true once the read for this id was refused or did not
 * reach the API, so a pane can show its not-previewable fallback where Accounted's `<object>` fell back to its
 * content (DocumentViewerPane). Both are null/false while the read is in flight and for a null id.
 */
export function useInlineDocument(documentId: string | null | undefined): {
  url: string | null;
  failed: boolean;
} {
  const [loaded, setLoaded] = useState<{
    id: string;
    url: string | null;
  } | null>(null);
  useEffect(() => {
    if (!documentId) return;
    let cancelled = false;
    let url: string | null = null;
    (async () => {
      try {
        const res = await apiFetch(`/documents/${documentId}/inline`);
        if (cancelled) return;
        if (!res.ok) {
          setLoaded({ id: documentId, url: null });
          return;
        }
        const blob = await res.blob();
        if (cancelled) return;
        url = URL.createObjectURL(blob);
        setLoaded({ id: documentId, url });
      } catch {
        // A failed read leaves the preview empty, as a broken inline src did.
        if (!cancelled) setLoaded({ id: documentId, url: null });
      }
    })();
    return () => {
      cancelled = true;
      if (url) URL.revokeObjectURL(url);
    };
  }, [documentId]);

  if (!loaded || loaded.id !== documentId) return { url: null, failed: false };
  return { url: loaded.url, failed: loaded.url === null };
}

/**
 * useInlineDocumentUrl for a list of documents (AttachmentPreviewSheet renders one preview per attachment in a map,
 * where a hook per row cannot be called): each id's inline bytes as an object URL, keyed by id. An id is missing from
 * the map while its read is in flight or when it failed; every URL is revoked when the id list changes or the
 * component unmounts.
 */
export function useInlineDocumentUrls(
  documentIds: readonly string[],
): Record<string, string> {
  const key = documentIds.join(",");
  const [loaded, setLoaded] = useState<{
    key: string;
    urls: Record<string, string>;
  } | null>(null);

  useEffect(() => {
    const ids = key ? key.split(",") : [];
    if (ids.length === 0) return;
    let cancelled = false;
    const created: string[] = [];
    for (const id of ids) {
      (async () => {
        try {
          const res = await apiFetch(`/documents/${id}/inline`);
          if (!res.ok || cancelled) return;
          const blob = await res.blob();
          if (cancelled) return;
          const url = URL.createObjectURL(blob);
          created.push(url);
          setLoaded((prev) => ({
            key,
            urls: { ...(prev?.key === key ? prev.urls : {}), [id]: url },
          }));
        } catch {
          // A failed read leaves that preview empty, as a broken inline src did.
        }
      })();
    }
    return () => {
      cancelled = true;
      for (const url of created) URL.revokeObjectURL(url);
    };
  }, [key]);

  return loaded && loaded.key === key ? loaded.urls : {};
}
