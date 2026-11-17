import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/documents/link-documents.ts (documents.api.03), the helper that links uploaded underlag
 * to a verifikat via POST /documents/{id}/link. JournalEntryForm (bookkeeping.web.05) calls it AFTER the entry is
 * committed, so the stub must keep the original contract: never throw, never swallow. Non-throwing (markPortStub):
 * every target resolves into `failed` (status 0, as an unanswered request), so the form shows its "verifikation
 * skapad, men underlag saknas" toast and keeps the files, never a false success and never a "skapande misslyckades"
 * for a voucher that exists (DECISIONS 2026-11-17 bookkeeping.web.05). The types and formatFailedDocumentNames are
 * copied as the TS spells them; documents replaces the file when it ports the helper.
 */

export interface DocumentLinkTarget {
  /** documents.id: the row POST /api/documents/{id}/link is addressed at. */
  documentId: string;
  /** Shown to the user when this document fails to attach. */
  fileName?: string | null;
  /** Inbox item consumed by this link (the "choose from inbox" flow). */
  inboxItemId?: string | null;
  /** Bank transaction the document should also be pinned to. */
  transactionId?: string | null;
}

export interface DocumentLinkFailure {
  documentId: string;
  fileName: string | null;
  /** HTTP status, or 0 when the request never produced a response (offline). */
  status: number;
  /** Structured error code from the API envelope, when the server sent one. */
  code: string | null;
  /** Best-effort human-readable reason (envelope message or thrown message). */
  reason: string | null;
}

export interface LinkDocumentsResult {
  /** documentIds that attached, in input order. */
  linked: string[];
  /** Everything that did not attach. Empty means the underlag is on the books. */
  failed: DocumentLinkFailure[];
  /** First document that attached: the "first linked doc wins" pin source. */
  firstLinkedId: string | null;
  /** True when nothing failed (also true for an empty target list). */
  allLinked: boolean;
}

export interface LinkDocumentsOptions {
  /** Injectable fetch, for tests. Defaults to the global fetch. */
  fetchImpl?: typeof fetch;
}

export async function linkDocuments(
  targets: DocumentLinkTarget[],
  _journalEntryId: string,
  _options: LinkDocumentsOptions = {},
): Promise<LinkDocumentsResult> {
  markPortStub("src/lib/documents/link-documents.ts:linkDocuments");
  const failed = targets.map((target) => ({
    documentId: target.documentId,
    fileName: target.fileName?.trim() ? target.fileName.trim() : null,
    status: 0,
    code: null,
    reason: null,
  }));
  return {
    linked: [],
    failed,
    firstLinkedId: null,
    allLinked: failed.length === 0,
  };
}

/**
 * Comma-separated file names for the "these did not attach" message. Falls
 * back to the document id so a nameless document is still identifiable: the
 * user must always be able to tell WHICH underlag is missing.
 */
export function formatFailedDocumentNames(
  failures: DocumentLinkFailure[],
): string {
  return failures.map((f) => f.fileName ?? f.documentId).join(", ");
}
