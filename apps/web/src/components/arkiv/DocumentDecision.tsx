"use client";

import { markPortStub, PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/arkiv/DocumentDecision.tsx (arkiv.web.01), the decision sheet the invoice inbox
 * (InvoiceInboxWorkspace, integrations_core.web.04) keeps mounted and opens with a document. Closed (`doc` null) the
 * original renders no sheet, so the stub renders nothing then; opening it throws until arkiv ports it.
 */
export interface DecisionDocument {
  document_id: string;
  file_name: string;
  created_at: string;
  page_count: number | null;
  doc_type: string | null;
  /** The question the row came from. */
  question: "held" | "type" | "fields";
  relevance_reason?: string | null;
  addressed_to?: string | null;
  summary?: string | null;
  suggested_type?: string | null;
  /** An image is shown as itself in the preview; anything else as its highlighted line. */
  mime_type?: string | null;
}

export function DocumentDecision({
  doc,
}: {
  doc: DecisionDocument | null;
  onClose: () => void;
  onSaved: (message: string) => void;
  onFailed: () => void;
}) {
  if (!doc) {
    markPortStub("src/components/arkiv/DocumentDecision.tsx:DocumentDecision");
    return null;
  }
  throw new PortStub(
    "src/components/arkiv/DocumentDecision.tsx:DocumentDecision",
  );
}
