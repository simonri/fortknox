/**
 * Invalidate cached reference data after a client-side write.
 *
 * Call this from the success path of any dialog or page that creates,
 * updates or deletes a period, account, cash account, setting, dimension,
 * booking template, customer, supplier or article, so every picker mounted
 * anywhere refetches immediately. Client-only: it reaches the query cache.
 *
 * Fortknox: TanStack Query in place of SWR. SWR's global `mutate(filter)` had
 * a module-level cache; TanStack's cache lives on the app's QueryClient, which
 * ReactQueryProvider registers here when it creates it. Invalidating marks
 * every matching entry stale and refetches the mounted ones (the dedupe/stale
 * window is bypassed, as mutate() bypassed SWR's).
 */

import type { QueryClient } from "@tanstack/react-query";
import { isReferenceKey, type ReferenceKind } from "./keys";

export type { ReferenceKind };

let referenceQueryClient: QueryClient | null = null;

/** The app's QueryClient, registered once by ReactQueryProvider. */
export function registerReferenceQueryClient(client: QueryClient): void {
  referenceQueryClient = client;
}

export function invalidateReferenceData(
  kind: ReferenceKind | ReferenceKind[],
): Promise<unknown> {
  const kinds = new Set<string>(Array.isArray(kind) ? kind : [kind]);
  // No client yet means no cache entry to refresh: SWR's mutate resolved too.
  if (!referenceQueryClient) return Promise.resolve([]);
  return referenceQueryClient.invalidateQueries({
    predicate: (query) =>
      isReferenceKey(query.queryKey) && kinds.has(query.queryKey[0]),
  });
}
