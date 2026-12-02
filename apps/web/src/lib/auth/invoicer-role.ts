import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/auth/invoicer-role.ts (auth owns it, auth.api.04) for the settings sections
 * (lib/navigation/settings-sections.ts, ported ahead by tenancy.delta.01 for the settings top bar). isInvoicerRole is
 * the one-line role test, copied as the TS spells it so the settings layout renders for every other role;
 * isInvoicerPagePath is reached only for the invoicing-only role. Rows: docs/port/manifest/stubs/tenancy.csv.
 */
export const INVOICER_ROLE = "invoicer";

export function isInvoicerRole(role: string | null | undefined): boolean {
  return role === INVOICER_ROLE;
}

export function isInvoicerPagePath(_path: string): boolean {
  throw new PortStub("src/lib/auth/invoicer-role.ts:isInvoicerPagePath");
}
