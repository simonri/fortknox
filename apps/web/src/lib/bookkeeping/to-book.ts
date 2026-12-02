import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/bookkeeping/to-book.ts toBookDoor (bookkeeping.api.16), read by the command palette
 * (web_shell.delta.01). The booking screen is off until its rollout lands (the dashboard context answers
 * bookingScreen false), so the door is the page the link led to before it.
 */
export function toBookDoor(_bookingScreen: boolean, before: string): string {
  markPortStub("src/lib/bookkeeping/to-book.ts:toBookDoor");
  return before;
}
