import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/supplier-invoices/use-attest-policy-on.ts (purchasing.web.05): whether the active
 * company has its attest policy on. Undefined, its loading value, which companyAttestsSupplierInvoices reads as off.
 * Row: docs/port/manifest/stubs/parties.csv.
 */
export function useAttestPolicyOn(): boolean | undefined {
  markPortStub(
    "src/components/supplier-invoices/use-attest-policy-on.ts:useAttestPolicyOn",
  );
  return undefined;
}
