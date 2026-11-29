/**
 * Web copy, in part, of Accounted's src/lib/api/content-disposition.ts (platform.api.01; the server port is
 * services/api/src/api/common/content_disposition.py): the filename reader the invoice detail page uses, copied
 * verbatim by invoicing.web.01. The header builder is server-side only.
 */

/** Read the preferred UTF-8 filename from a Content-Disposition header. */
export function contentDispositionFilename(
  header: string | null,
): string | null {
  if (!header) return null;

  const extended = header.match(/(?:^|;)\s*filename\*=UTF-8''([^;]*)/i);
  if (extended?.[1]) {
    try {
      return decodeURIComponent(extended[1]);
    } catch {
      // Fall through to the ASCII quoted-string form.
    }
  }

  return header.match(/(?:^|;)\s*filename="([^"]*)"/i)?.[1] ?? null;
}
