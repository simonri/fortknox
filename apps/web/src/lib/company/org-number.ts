// Web copy of effectiveOrgNumber from Accounted's src/lib/company/org-number.ts (tenancy.api.06; api.companies.org_number).
import { orgNumberKey } from "@/lib/invariants/org-number";

/**
 * Which stored copy of the company's organisationsnummer counts, as written.
 * The company keeps two: company_settings.org_number, the maintained value,
 * and companies.org_number, the onboarding snapshot and the duplicate-company
 * guard. The settings copy leads; the company copy stands in when the settings
 * hold nothing or something that does not read as a number. An empty string is
 * no number, whichever copy holds it. When neither reads as one, the value is
 * returned as it is, so a door can refuse it by name.
 *
 * As written because a 12-digit form is the exact answer for a filing, where
 * the 10-digit key would leave the owner's birth century to a guess.
 */
export function effectiveOrgNumber(
  settingsValue: string | null | undefined,
  companyValue: string | null | undefined,
): string | null {
  const settings = settingsValue?.trim() || null;
  const company = companyValue?.trim() || null;
  if (orgNumberKey(settings) !== null) return settings;
  if (orgNumberKey(company) !== null) return company;
  return settings ?? company;
}
