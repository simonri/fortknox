import { normalizeOrgNumber } from "@/lib/invariants/org-number";

/**
 * The browser half of Accounted's src/lib/company/org-number-rule.ts (tenancy.api.06's row): the lock the settings
 * form asks before it offers the org number field, copied by tenancy.delta.03 for CompanyInfoForm. The rule itself
 * (decideOrgNumberChange, checkNewOrgNumber) is the save's, on the API side, and comes with that row.
 *
 * The number is writable while the company has no valid one stored, and never again once it has. "Valid" is
 * normalizeOrgNumber (the web copy in lib/invariants/org-number.ts). Either stored copy counts:
 * company_settings.org_number or companies.org_number.
 */

/** The valid number the company already has, from either stored copy, or null. */
export function lockedOrgNumber(
  storedSettings: string | null | undefined,
  storedCompany: string | null | undefined,
): string | null {
  return (
    normalizeOrgNumber(storedSettings) ?? normalizeOrgNumber(storedCompany)
  );
}
