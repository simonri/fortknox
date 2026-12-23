import { TO_BOOK_RETURN_PARAM } from "@/lib/bookkeeping/to-book";
import { INKORG_FOCUS_QUERY, INKORG_HREF } from "@/lib/inkorg/flag";

/**
 * inboxFocusHref alone, with its TS body, from Accounted's src/components/dashboard/StepItems.tsx (reports.web.06), for
 * Att bokföra's document rows. The owner's port of the Hem steps replaces this file and keeps the export.
 */

/**
 * The Inkommande address that opens one document in its focus view
 * (InkorgPage reads `fokus`), with the list to return to when it was opened
 * from Att bokföra (`tillbaka`, InkorgPage reads it through toBookReturnPath).
 */
export function inboxFocusHref(
  href: string,
  id: string,
  back?: string | null,
): string {
  if (href !== INKORG_HREF) return href;
  const params = new URLSearchParams({ [INKORG_FOCUS_QUERY]: id });
  if (back) params.set(TO_BOOK_RETURN_PARAM, back);
  return `${INKORG_HREF}?${params}`;
}
