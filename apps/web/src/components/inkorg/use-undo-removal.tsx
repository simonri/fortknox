"use client";

import type { ToastActionElement } from "@fortknox/ui/components/toast";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of useUndoRemoval from Accounted's src/components/inkorg/use-undo-removal.tsx (documents.web.03): the
 * "Ångra" action of a removal's toast, which puts the items back through POST /api/inkorg/items/restore. The route
 * is served, but the hook restores through removed-items-client.ts (documents.web.02 part 2, not landed when part 1
 * ported InkorgPage), and the inbox calls the hook on every render, so the stub marks itself and its action is absent:
 * the removal toast shows without "Ångra", as it did at the previous pin. documents replaces this
 * file with the port (whose action is always an element).
 */
export function useUndoRemoval(
  /** The items that are back, so the page can read the inbox again (and open the one that was in focus). */
  _onRestored: (inboxItemIds: string[]) => void | Promise<void>,
): (inboxItemIds: readonly string[]) => ToastActionElement | undefined {
  markPortStub("src/components/inkorg/use-undo-removal.tsx:useUndoRemoval");
  return () => undefined;
}
