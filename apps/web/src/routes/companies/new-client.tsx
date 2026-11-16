import { useQuery } from "@tanstack/react-query";
import { createFileRoute } from "@tanstack/react-router";
import OnboardingJourney from "@/components/onboarding/journey/OnboardingJourney";
import OnboardingBackdrop from "@/components/onboarding/OnboardingBackdrop";
import { useRequireAuth } from "@/lib/auth/use-require-auth";
import { apiFetch } from "@/lib/extensions/api-fetch";
import { useReplaceRedirect } from "@/lib/navigation/redirect";
import { CompaniesLoading } from "./-loading";

/**
 * Client company creation from the byrå cockpit (WL-15): exactly today's
 * creation journey (company form, fiscal year, voucher series defaults), but
 * bound EXPLICITLY to the byrå team so the new company lands under the byrå
 * (companies.team_id = byrå team), the team sync grants the whole byrå
 * access, and the trial-suppression trigger keys on the byrå binding.
 *
 * Server-gated to byrå team owner/admin (creation is a commercial act: +1 on
 * the byrå's invoice). The company creation service enforces the same gate,
 * so a member cannot bypass this page through the API.
 *
 * Fortknox: the server page's getByraMembership gate and isScbConfigured() are GET /clients/new-client; its
 * `redirect` is where the page sent a non-byrå user ('/') or a plain member ('/clients').
 */
export const Route = createFileRoute("/companies/new-client")({
  component: NewClientCompanyPage,
  pendingComponent: CompaniesLoading,
});

type NewClientContext =
  | { redirect: string }
  | {
      redirect: null;
      userId: string;
      teamId: string;
      companySearchEnabled: boolean;
    };

function NewClientCompanyPage() {
  const signedIn = useRequireAuth();
  const { data, error } = useQuery({
    queryKey: ["clients", "new-client"],
    queryFn: async (): Promise<NewClientContext> => {
      const res = await apiFetch("/clients/new-client", { cache: "no-store" });
      if (!res.ok)
        throw new Error(`GET /clients/new-client failed: ${res.status}`);
      return ((await res.json()) as { data: NewClientContext }).data;
    },
    enabled: signedIn,
    staleTime: 0,
  });
  useReplaceRedirect(data?.redirect);

  // A failed read throws into the page boundary, as the server component threw into error.tsx.
  if (error) throw error;
  if (!data) return <CompaniesLoading />;
  if (data.redirect !== null) return null;

  return (
    <div className="min-h-screen bg-background">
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
