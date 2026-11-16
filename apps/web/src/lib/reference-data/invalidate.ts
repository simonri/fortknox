import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/reference-data/invalidate.ts (ledger.api.08), which the settings panels
 * (tenancy.web.01) call after a successful write so every reference-data picker refetches; ledger replaces it with the
 * port over its query cache. Async, so the stub rejects the promise its callers fire and forget after a committed
 * write instead of throwing into their success path. Row: docs/port/manifest/stubs/tenancy.csv.
 */

/** keys.ts REFERENCE_KINDS. */
export type ReferenceKind =
  | "company_settings"
  | "ref:fiscal-periods"
  | "ref:cash-accounts"
  | "ref:accounts"
  | "ref:dimensions"
  | "ref:booking-templates"
  | "ref:customers"
  | "ref:suppliers"
  | "ref:articles";

export async function invalidateReferenceData(
  _kind: ReferenceKind | ReferenceKind[],
): Promise<unknown> {
  throw new PortStub(
    "src/lib/reference-data/invalidate.ts:invalidateReferenceData",
  );
}
