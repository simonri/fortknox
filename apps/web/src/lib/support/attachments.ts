/**
 * Typed stub values of Accounted's src/lib/support/attachments.ts (workspace.api.01), which SupportLink
 * (web_shell.web.03) reads: the transport limits and the type check, copied verbatim and pinned by
 * components/ui/support-link.test.tsx (RULINGS 1). The workspace module replaces this file with the full port
 * (sanitizeAttachmentFilename, supportAttachmentFilename) and closes its row in stubs/web_shell.csv.
 */

/** What a support reader can actually open without extra tooling. */
export const SUPPORT_ATTACHMENT_TYPES = [
  "image/jpeg",
  "image/png",
  "image/webp",
  "application/pdf",
] as const;

export const SUPPORT_MAX_ATTACHMENTS = 5;

/**
 * Total bytes across all attachments in one message.
 *
 * Vercel rejects a request body over 4.5 MB before the function runs (see
 * lib/documents/upload-size.ts), so the ceiling has to leave room for the
 * multipart envelope and the message text on top of the files themselves.
 * Self-hosted has no such proxy limit, but the same cap applies there: a
 * support mailbox is not a file transfer service.
 */
export const SUPPORT_MAX_ATTACHMENT_TOTAL_MB = 4;
export const SUPPORT_MAX_ATTACHMENT_TOTAL_BYTES =
  SUPPORT_MAX_ATTACHMENT_TOTAL_MB * 1024 * 1024;

export function isSupportedAttachmentType(
  type: string | null | undefined,
): boolean {
  return (SUPPORT_ATTACHMENT_TYPES as readonly string[]).includes(
    String(type ?? "").toLowerCase(),
  );
}

/** The `accept` attribute for the file picker: same list, one source of truth. */
export const SUPPORT_ATTACHMENT_ACCEPT = SUPPORT_ATTACHMENT_TYPES.join(",");
