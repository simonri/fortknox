import { useQuery } from "@tanstack/react-query";
import { createFileRoute } from "@tanstack/react-router";
import BankIdCompanyPicker, {
  type EnrichmentCompanyRole,
} from "@/components/onboarding/BankIdCompanyPicker";
import { readInviteCookie } from "@/lib/auth/consume-invite-cookie";
import { useRequireAuth } from "@/lib/auth/use-require-auth";
import { apiFetch } from "@/lib/extensions/api-fetch";
import { useReplaceRedirect } from "@/lib/navigation/redirect";
import { useSearchParams } from "@/lib/navigation/use-search-params";

/**
 * /select-company: the door to adding a company.
 *
 * Reached from "Lägg till företag" in the app (?choose=1) and as the landing
 * after a BankID login. It renders only when there is something to choose:
 * companies the user's BankID says they run (CompanyRoles) that are not in
 * Fortknox yet. Everything else goes straight through (founder direction
 * 2026-09-14): no new engagements means the onboarding journey, and a
 * BankID login that finds nothing new opens the company the user already
 * has. Companies the user already belongs to are never listed here; opening
 * one is the in-app switcher's job.
 *
 * Fortknox: the server page's reads and decisions are POST /select-company (api.companies.page_endpoints): the
 * invite recovery (a POST: accepting the invite writes), the memberships, the greeting name, the BankID enrichment and
 * the pending-invite hint. The API is another origin, so the page sends the invite cookie's token and ?choose along.
 */
export const Route = createFileRoute("/select-company")({
  component: SelectCompanyPage,
});

type SelectCompanyAnswer =
  | { redirect: string }
  | {
      redirect: null;
      firstName: string | null;
      roles: EnrichmentCompanyRole[];
      enrichmentStale: boolean;
      hasPendingInvite: boolean;
    };

function SelectCompanyPage() {
  const signedIn = useRequireAuth();
  const choose = useSearchParams().get("choose");
  const { data, error } = useQuery({
    queryKey: ["select-company", choose],
    queryFn: async (): Promise<SelectCompanyAnswer> => {
      const inviteToken = readInviteCookie();
      const res = await apiFetch("/select-company", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          ...(inviteToken ? { invite_token: inviteToken } : {}),
          ...(choose ? { choose } : {}),
        }),
      });
      if (!res.ok)
        throw new Error(`POST /select-company failed: ${res.status}`);
      return ((await res.json()) as { data: SelectCompanyAnswer }).data;
    },
    enabled: signedIn,
    staleTime: 0,
    gcTime: 0,
    retry: false,
    // Once per page load, as the server page ran it: never again on focus or reconnect (it accepts invites).
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
  useReplaceRedirect(data?.redirect);

  // A failed read throws into the page boundary, as the server component threw into error.tsx.
  if (error) throw error;
  if (!data || data.redirect !== null) return null;

  return (
    <BankIdCompanyPicker
      firstName={data.firstName}
      roles={data.roles}
      enrichmentStale={data.enrichmentStale}
      hasPendingInvite={data.hasPendingInvite}
    />
  );
}
