// Non-throwing stub of Accounted's src/lib/company-lookup/fetch-company-lookup.ts (company_lookup.api.03) for the setup of
// a registered company (corporate.web.04): the outcome is always `disabled`, Accounted's own answer when the lookup is
// off, which sends the founder to the manual fields. company_lookup replaces it with its port. Row:
// docs/port/manifest/stubs/corporate.csv.

import type { CompanyLookupResult } from "@/lib/company-lookup/types";
import { markPortStub } from "@/lib/port-stub";

/** `not_found` also carries the SCB hint (RegistryHint) in Accounted; it comes with the port. */
export type CompanyLookupOutcome =
  | { status: "found"; result: CompanyLookupResult }
  | { status: "not_found" }
  | { status: "disabled" }
  | { status: "error" }
  | { status: "aborted" };

export async function fetchCompanyLookup(
  _orgNumber: string,
  _opts: { ticEnabled: boolean; signal?: AbortSignal },
): Promise<CompanyLookupOutcome> {
  markPortStub(
    "src/lib/company-lookup/fetch-company-lookup.ts:fetchCompanyLookup",
  );
  return { status: "disabled" };
}
