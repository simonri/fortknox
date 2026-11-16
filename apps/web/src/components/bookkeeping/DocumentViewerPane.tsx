"use client";

import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/bookkeeping/DocumentViewerPane.tsx (bookkeeping.web.04), with its props, for the
 * underlag beside the inbox booking dialogs (BookDirectlyDialog, EditKonteringDialog, integrations_core.web.03).
 * Rendering it throws until bookkeeping ports it.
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

export default function DocumentViewerPane(
  _props: DocumentViewerPaneProps,
): never {
  throw new PortStub(
    "src/components/bookkeeping/DocumentViewerPane.tsx:default",
  );
}
