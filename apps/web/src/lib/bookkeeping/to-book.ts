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
