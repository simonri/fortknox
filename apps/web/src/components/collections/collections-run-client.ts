import type { BatchItem } from "@/lib/collections/batch";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/collections/collections-run-client.ts (invoicing.web.09): the company's pending
 * daily collections run. It answers "none", the state before it is read.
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
  return { run: null, reload: async () => {} };
}
