import type { DimensionDto } from "@/components/dimensions/types";
import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/reference-data/fetchers.ts fetchDimensions (ledger.api.08), the registry refetch
 * EditAccountDialog (bookkeeping.web.03) falls back on when a picked dimension value code is missing from the cached
 * registry. Ledger replaces it with the port. Row: docs/port/manifest/stubs/bookkeeping.csv.
 */
export function fetchDimensions(): Promise<DimensionDto[]> {
  // Rejects rather than throws: the caller chains .catch on the promise.
  return Promise.reject(
    new PortStub("src/lib/reference-data/fetchers.ts:fetchDimensions"),
  );
}
