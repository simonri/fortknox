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

/** InboxDocumentKind as the TS wrote it, for the invoice inbox (InvoiceInboxWorkspace, integrations_core.web.04). */
export type InboxDocumentKind =
  | "receipt"
  | "supplier_invoice"
  | "credit_note"
  | "government_letter"
  | "other";

/** resolveInboxKind: the kind the invoice inbox (integrations_core.web.04) shows for an item. */
export function resolveInboxKind(
  _item: InboxKindSource,
): InboxDocumentKind | null {
  throw new PortStub("src/lib/documents/inbox-kind.ts:resolveInboxKind");
}
