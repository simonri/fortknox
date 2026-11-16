import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/documents/inbox-kind.ts readsAsCredit (documents.api.03), which the credit-note rail
 * (InboxCreditNotePanel, integrations_core.web.03) reads.
 */
export interface InboxKindSource {
  kind_hint?: string | null;
  extracted_data?: {
    documentKind?: string | null;
    totals?: {
      subtotal?: unknown;
      vatAmount?: unknown;
      total?: unknown;
    } | null;
  } | null;
}

export function readsAsCredit(
  _extracted: InboxKindSource["extracted_data"],
  _options: { labelled: boolean },
): boolean {
  throw new PortStub("src/lib/documents/inbox-kind.ts:readsAsCredit");
}
