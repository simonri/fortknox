import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/documents/upload-size.ts (documents.api.03): isShrinkableImage, which SupportLink
 * (web_shell.web.03) reads for an attachment over the budget. Non-throwing: it answers false, so an oversized
 * attachment is refused with the size message instead of being re-encoded (shrinkImageForUpload is a stub too). The
 * documents module replaces this file with the port and closes its row in stubs/web_shell.csv.
 */
export function isShrinkableImage(_type: string | null | undefined): boolean {
  markPortStub("src/lib/documents/upload-size.ts:isShrinkableImage");
  return false;
}
