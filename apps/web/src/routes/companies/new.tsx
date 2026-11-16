import { useQuery } from "@tanstack/react-query";
import { createFileRoute } from "@tanstack/react-router";
import { SessionTimeoutController } from "@/components/auth/SessionTimeoutController";
import OnboardingJourney from "@/components/onboarding/journey/OnboardingJourney";
import OnboardingBackdrop from "@/components/onboarding/OnboardingBackdrop";
import { useRequireAuth } from "@/lib/auth/use-require-auth";
import { apiFetch } from "@/lib/extensions/api-fetch";
import { useReplaceRedirect } from "@/lib/navigation/redirect";
import { CompaniesLoading } from "./-loading";

/**
 * Add-another-company: the same journey as first-run onboarding in
 * mode='add' (quiet escape link back to the app, no BankID prefill:
 * this route takes no ?org_number, exactly like the old wizard page).
 *
 * Fortknox: the server page's ensure_user_team RPC and isScbConfigured() are POST /company/new/context (a POST: it
 * creates the personal team when there is none).
 */
export const Route = createFileRoute("/companies/new")({
  component: NewCompanyPage,
  pendingComponent: CompaniesLoading,
});

interface NewCompanyContext {
  userId: string;
  teamId: string;
  companySearchEnabled: boolean;
}

function NewCompanyPage() {
  const signedIn = useRequireAuth();
  const { data, error } = useQuery({
    queryKey: ["company", "new", "context"],
    queryFn: async (): Promise<NewCompanyContext> => {
      const res = await apiFetch("/company/new/context", { method: "POST" });
      if (!res.ok)
        throw new Error(`POST /company/new/context failed: ${res.status}`);
      return ((await res.json()) as { data: NewCompanyContext }).data;
    },
    enabled: signedIn,
    staleTime: 0,
    gcTime: 0,
    retry: false,
  });

  // Deterministic personal-team attachment (WL-08): ensure_user_team returns
  // the user's PERSONAL team (creating one if missing). The previous bare
  // `.limit(1)` membership pick could hand a consultant's new private company
  // to their byrå team; byrå client creation binds its team explicitly via
  // /companies/new-client instead. No team: back to the login, as the page did.
  useReplaceRedirect(error ? "/login" : null);
  if (!data) return <CompaniesLoading />;

  return (
    <div className="min-h-dvh bg-background">
      <SessionTimeoutController />
      <OnboardingBackdrop />
      <OnboardingJourney
        userId={data.userId}
        teamId={data.teamId}
        mode="add"
        companySearchEnabled={data.companySearchEnabled}
      />
    </div>
  );
}
