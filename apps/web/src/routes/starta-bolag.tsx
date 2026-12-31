import { useQuery } from "@tanstack/react-query";
import { createFileRoute } from "@tanstack/react-router";
import { useTranslations } from "use-intl";
import { SessionTimeoutController } from "@/components/auth/SessionTimeoutController";
import { FormationFlow } from "@/components/formation/FormationFlow";
import { LegalAcceptanceGate } from "@/components/legal/LegalAcceptanceGate";
import { StandalonePage } from "@/components/standalone/StandalonePage";
import { FORMATION_PATH } from "@/lib/company/no-company-routes";
import { useDashboardTabTitle } from "@/lib/dashboard/tab-title";
import { apiFetch } from "@/lib/extensions/api-fetch";
import type { FormationView } from "@/lib/formation/store";
import type { AcceptanceState } from "@/lib/legal/acceptance";
import { useReplaceRedirect } from "@/lib/navigation/redirect";
import { useAuth } from "@/providers/auth";

/**
 * /starta-bolag: start an aktiebolag. The interview, the free package, and
 * the setup once Bolagsverket has registered the company
 * (components/formation).
 *
 * "Starta aktiebolag" sits outside the app shell: a founder may have no
 * company yet (lib/company/no-company-routes.ts). Like onboarding, a new
 * signup meets the terms here before the first company exists.
 *
 * Port of Accounted's src/app/starta-bolag/page.tsx and layout.tsx. Fortknox: their server reads are GET
 * /formation/page.
 */
export const Route = createFileRoute("/starta-bolag")({
  component: StartaBolagPage,
  head: () => ({ meta: [{ title: "Starta aktiebolag" }] }),
});

interface FormationPageData {
  formation: FormationView | null;
  tic_enabled: boolean;
  shareholder_agreement: boolean;
  acceptance: AcceptanceState | null;
}

function StartaBolagPage() {
  const { isLoading, isAuthenticated } = useAuth();
  const t = useTranslations("formation");
  useDashboardTabTitle(t("meta_title"));
  useReplaceRedirect(
    !isLoading && !isAuthenticated ? `/login?next=${FORMATION_PATH}` : null,
  );
  const { data, error } = useQuery({
    queryKey: ["formation", "page"],
    queryFn: async (): Promise<FormationPageData> => {
      const res = await apiFetch("/formation/page");
      if (!res.ok) throw new Error(`GET /formation/page failed: ${res.status}`);
      return ((await res.json()) as { data: FormationPageData }).data;
    },
    enabled: !isLoading && isAuthenticated,
    retry: false,
    // Once per page load, as the server page ran it: the flow keeps its own answers from there.
    staleTime: Number.POSITIVE_INFINITY,
    gcTime: 0,
    refetchOnReconnect: false,
  });

  // A failed read throws into the page boundary, as the server component threw into error.tsx.
  if (error) throw error;
  if (!data) return null;

  return (
    <>
      <SessionTimeoutController />
      <StandalonePage width="guide">
        <FormationFlow
          initial={data.formation}
          ticEnabled={data.tic_enabled}
          shareholderAgreement={data.shareholder_agreement}
        />
      </StandalonePage>
      {data.acceptance && (
        // biome-ignore lint/a11y/useValidAriaRole: the person's company role, not an ARIA role.
        <LegalAcceptanceGate
          state={data.acceptance}
          pathname={FORMATION_PATH}
          company={null}
          role={null}
        />
      )}
    </>
  );
}
