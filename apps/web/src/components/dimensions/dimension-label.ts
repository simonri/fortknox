import type { DimensionDto } from "@/components/dimensions/types";
import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/dimensions/dimension-label.ts (ledger.web.01), which the verifikat page
 * (bookkeeping.web.01) calls for the label of a tagged line's dimension; it throws until ledger ports it, so a
 * verifikat with dimension-tagged lines lands on the page boundary meanwhile. Row: docs/port/manifest/stubs/bookkeeping.csv.
 */
export function dimensionDisplayName(
  _registry:
    | ReadonlyArray<Pick<DimensionDto, "sie_dim_no" | "name">>
    | null
    | undefined,
  _sieDimNo: string | number,
): string {
  throw new PortStub(
    "src/components/dimensions/dimension-label.ts:dimensionDisplayName",
  );
}
