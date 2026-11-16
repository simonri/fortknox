import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/reference-data/invalidate.ts (ledger.api.08), which the migration wizard
 * (ArcimMigrationWorkspace, integrations_core.web.02) calls after each SIE file so every cached account and
 * fiscal-period picker refetches. Ledger ports it with the reference-data cache and its ReferenceKind union
 * (src/lib/reference-data/keys.ts).
 */
export type ReferenceKind = string;

export function invalidateReferenceData(
  _kind: ReferenceKind | ReferenceKind[],
): Promise<unknown> {
  throw new PortStub(
    "src/lib/reference-data/invalidate.ts:invalidateReferenceData",
  );
}
