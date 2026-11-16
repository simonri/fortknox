import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/skatteverket/ombud-appoint.ts (skatteverket.web.01) useOmbudAppointWithToasts,
 * the ombud deep-link and grant check the settings Skatteverket panel (SkatteverketConnectPanel, tenancy.web.01)
 * mounts; skatteverket replaces it with the port. Row: docs/port/manifest/stubs/tenancy.csv.
 */

export type OmbudVerifyResult =
  | "granted"
  | "not_yet"
  | "rate_limited"
  | "failed";

export function useOmbudAppointWithToasts(
  _onVerified: (result: OmbudVerifyResult) => void,
): { appoint: () => Promise<void>; linking: boolean; checking: boolean } {
  throw new PortStub(
    "src/components/skatteverket/ombud-appoint.ts:useOmbudAppointWithToasts",
  );
}
