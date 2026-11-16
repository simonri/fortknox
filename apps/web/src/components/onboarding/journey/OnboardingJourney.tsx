import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/onboarding/journey/OnboardingJourney.tsx (onboarding.web.04), the company
 * creation journey /companies/new and /companies/new-client (tenancy.web.01) render: renders nothing until the owner
 * ports it. Row: docs/port/manifest/stubs/tenancy.csv.
 */
interface OnboardingJourneyProps {
  teamId: string;
  userId: string;
  mode?: "first" | "add";
  initialOrgNumber?: string;
  initialEntityType?: string;
  initialLegalName?: string;
  /** A pending invitation exists for this user's email: an invitee has
   *  likely landed here by mistake (lost invite cookie), so the first
   *  question carries a "join via the link in the email" hint. */
  hasPendingInvite?: boolean;
  /** SCB credentials exist in this environment: the orgnr field suggests
   *  companies while a name is typed. Off: the field is orgnr-or-Enter. */
  companySearchEnabled?: boolean;
}

export default function OnboardingJourney(_props: OnboardingJourneyProps) {
  markPortStub(
    "src/components/onboarding/journey/OnboardingJourney.tsx:default",
  );
  return null;
}
