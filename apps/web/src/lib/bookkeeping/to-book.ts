import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/bookkeeping/to-book.ts (bookkeeping.api.16), read by the command palette
 * (web_shell.delta.01). toBookDoor and TO_BOOK_PATH are the head's, verbatim (web_shell.delta.02, for the palette's
 * command-palette-add-company test): the booking screen is off until its rollout lands (the dashboard context answers
 * bookingScreen false), so in the app the door is the page the link led to before it.
 */

/** Att bokföra. */
export const TO_BOOK_PATH = "/att-bokfora";

/**
 * Where a "book these" link leads (Hem's and Behöver dig's row, Börja, ⌘K,
 * onboarding): Att bokföra where the booking screen is switched on, else the
 * page the link led to before it.
 */
export function toBookDoor(bookingScreen: boolean, before: string): string {
  return bookingScreen ? TO_BOOK_PATH : before;
}

/** The address parameter that names the list to return to (as on the booking screen). */
export const TO_BOOK_RETURN_PARAM = "tillbaka";

/**
 * A return address to the list, with its filter, or null for anything else:
 * Inkommande's focus view, opened from a document row, returns there.
 *
 * Stub (documents.web.02, for InkorgPage): the head reads the address through booking-screen.ts safeReturnPath and
 * the list's filters, which bookkeeping ports with Att bokföra. Fortknox has no Att bokföra page yet, so no link
 * carries a return address to it: the stub answers null, the Inkorg opened any other way. Row:
 * docs/port/manifest/stubs/documents.csv.
 */
export function toBookReturnPath(
  raw: string | null | undefined,
): string | null {
  if (raw) markPortStub("src/lib/bookkeeping/to-book.ts:toBookReturnPath");
  return null;
}
