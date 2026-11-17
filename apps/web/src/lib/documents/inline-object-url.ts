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
  const [loaded, setLoaded] = useState<{ id: string; url: string } | null>(
    null,
  );

  useEffect(() => {
    if (!documentId) return;
    let cancelled = false;
    let url: string | null = null;
    (async () => {
      try {
        const res = await apiFetch(`/documents/${documentId}/inline`);
        if (!res.ok || cancelled) return;
        const blob = await res.blob();
        if (cancelled) return;
        url = URL.createObjectURL(blob);
        setLoaded({ id: documentId, url });
      } catch {
        // A failed read leaves the preview empty, as a broken inline src did.
      }
    })();
    return () => {
      cancelled = true;
      if (url) URL.revokeObjectURL(url);
    };
  }, [documentId]);

  return loaded && loaded.id === documentId ? loaded.url : null;
}
