import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/onboarding/BankIdCompanyPicker.tsx (onboarding.web.01), which /select-company
 * (tenancy.web.01) renders when the user's BankID engagements hold companies not yet added: renders nothing until the
 * owner ports it. Row: docs/port/manifest/stubs/tenancy.csv.
 */

/**
 * One CompanyRoles entry from the BankID enrichment (Accounted's src/lib/company-lookup/types.ts
 * EnrichmentCompanyRole, company_lookup): loosely typed here, with the fields the page filters on.
 */
export type EnrichmentCompanyRole = {
  companyRegistrationNumber?: string | null;
  positionEnd?: string | null;
} & Record<string, unknown>;

interface BankIdCompanyPickerProps {
  firstName: string | null;
  /** Active engagements not yet added, in CompanyRoles order. */
  roles: EnrichmentCompanyRole[];
  enrichmentStale: boolean;
  /** A pending invitation exists for this email but no invite token is at
   *  hand: point the user back to the link in the invitation email. */
  hasPendingInvite?: boolean;
}

export default function BankIdCompanyPicker(_props: BankIdCompanyPickerProps) {
  markPortStub("src/components/onboarding/BankIdCompanyPicker.tsx:default");
  return null;
}
