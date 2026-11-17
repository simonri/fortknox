import { markPortStub, PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/documents/shrink-image.ts (documents.api.03), which SupportLink (web_shell.web.03)
 * calls for an image over the attachment budget. Non-throwing: it hands the file back unchanged, which is what the
 * original does when it cannot re-encode (no createImageBitmap, a corrupt image), so the dialog reports the honest
 * size message. The documents module replaces this file with the port and closes its row in stubs/web_shell.csv.
 */
export async function shrinkImageForUpload(
  file: File,
  _maxBytes?: number,
): Promise<File> {
  markPortStub("src/lib/documents/shrink-image.ts:shrinkImageForUpload");
  return file;
}

/** shrink-image.ts PreparedUpload. */
export type PreparedUpload =
  | { ok: true; file: File }
  | { ok: false; message: string };

/**
 * Stub of prepareForMultipartUpload, which the verifikat attachments (JournalEntryAttachments, DocumentUploadZone;
 * bookkeeping, ported early by bookkeeping.web.01) call before an upload; the promise rejects until documents ports
 * it. Row: docs/port/manifest/stubs/bookkeeping.csv.
 */
export async function prepareForMultipartUpload(
  _file: File,
): Promise<PreparedUpload> {
  throw new PortStub(
    "src/lib/documents/shrink-image.ts:prepareForMultipartUpload",
  );
}
