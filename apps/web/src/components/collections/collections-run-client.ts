import type { PageBatchItem } from "@/lib/collections/overdue-banner";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/collections/collections-run-client.ts (invoicing.web.09): the company's pending
 * daily collections run. It answers "none", the state before it is read.
 */
export function usePendingCollectionsRun(
  _companyId: string | null | undefined,
  _enabled: boolean,
): {
  run: { id: string; items: PageBatchItem[] } | null;
  reload: () => Promise<void>;
} {
  markPortStub(
    "src/components/collections/collections-run-client.ts:usePendingCollectionsRun",
  );
  return { run: null, reload: async () => {} };
}
