import { useQuery } from "@tanstack/react-query";
import { createFileRoute, useRouterState } from "@tanstack/react-router";
import { SettingsLoadingSkeleton } from "@/components/settings/SettingsLoadingSkeleton";
import {
  type AnpassaPackage,
  AnpassaSettingsContent,
} from "@/components/settings/sections/AnpassaSettingsContent";
import { useCompany } from "@/contexts/CompanyContext";
import { apiFetch } from "@/lib/extensions/api-fetch";

/**
 * Företag → Anpassa: every package with its status and a switch (Profiles
 * and Suggestions, winding down and Anpassa). Read on the server from the
 * same resolved capabilities the menu reads; the open obligations of a
 * switched-off package come from the request's shared probe, so the menu and
 * this page never disagree about what winds down.
 *
 * ?package=<id> opens the page at that package (the Inkorg links here when an
 * answer needs a package that is switched off); an unknown id is ignored.
 *
 * Fortknox: the server component's reads are GET /settings/anpassa (api.companies.company_policy_endpoints), which
 * answers the packages as the page mapped them; a failed read renders the content's retry state (packages null), as
 * the page's `.catch(() => null)` did. redirectInvoicerOffPage waits for auth's invoicer page guard (FOLLOWUPS).
 */
export const Route = createFileRoute("/_app/settings/anpassa")({
  component: AnpassaSettingsPage,
});

interface AnpassaAnswer {
  profileNameSv: string;
  profileName: string;
  packages: AnpassaPackage[] | null;
}

function AnpassaSettingsPage() {
  const searchStr = useRouterState({ select: (s) => s.location.searchStr });
  const focusPackageId = new URLSearchParams(searchStr).get("package");
  const { company } = useCompany();
  const companyId = company?.id ?? null;
  const { data, isPending } = useQuery({
    queryKey: ["settings", "anpassa", companyId],
    queryFn: async (): Promise<AnpassaAnswer | null> => {
      const res = await apiFetch("/settings/anpassa", { cache: "no-store" });
      if (!res.ok) return null;
      return ((await res.json()) as { data: AnpassaAnswer }).data;
    },
    enabled: companyId !== null,
    staleTime: 0,
    retry: false,
  });

  if (companyId !== null && isPending) return <SettingsLoadingSkeleton />;
  if (!data?.packages)
    return (
      <AnpassaSettingsContent profileNameSv="" profileName="" packages={null} />
    );

  return (
    <AnpassaSettingsContent
      profileNameSv={data.profileNameSv}
      profileName={data.profileName}
      packages={data.packages}
      focusPackageId={focusPackageId ?? null}
    />
  );
}
