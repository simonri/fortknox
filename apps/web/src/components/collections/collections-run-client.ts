"use client";

import type { BatchItem } from "@/lib/collections/batch";
import { markPortStub } from "@/lib/port-stub";

const reload = async (): Promise<void> => {};

/**
 * Stub of Accounted's src/components/collections/collections-run-client.ts (invoicing.web.09), for the Att göra row
 * (reports.web.01): it read the pending run from the browser through supabase-js. Answers "not read", with which the
 * row links to /pending instead of opening the dialog in place, as Accounted's did when the read failed.
 */
export function usePendingCollectionsRun(
  _companyId: string | null | undefined,
  _enabled: boolean,
): {
  run: { id: string; items: BatchItem[] } | null;
  reload: () => Promise<void>;
} {
  markPortStub(
    "src/components/collections/collections-run-client.ts:usePendingCollectionsRun",
  );
  return { run: null, reload };
}
