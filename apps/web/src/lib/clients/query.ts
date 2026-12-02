import { queryOptions } from "@tanstack/react-query";
import type { BankSwitchCampaignView } from "@/components/clients/ClientsTable";
import type { ClientOverview } from "@/lib/clients/aggregate";
import { apiFetch } from "@/lib/extensions/api-fetch";

/**
 * GET /byra/overview (api.teams.page_endpoints): fetchClientOverview as the cockpit's server pages read it. `redirect`
 * is set for a user outside a byrå team, whom the pages sent to the dashboard. `bankSwitchCampaign` is the switch
 * campaign the Klienter page computed on the server (null while it is off). `includeAttest` asks for each client's
 * attest queues, as the Klienter list does.
 */
export type ByraOverviewAnswer =
  | { redirect: string }
  | ({
      redirect: null;
      bankSwitchCampaign: BankSwitchCampaignView | null;
    } & ClientOverview);

export function byraOverviewQuery(options: { includeAttest?: boolean } = {}) {
  const includeAttest = options.includeAttest === true;
  return queryOptions({
    queryKey: ["byra", "overview", { includeAttest }],
    queryFn: async (): Promise<ByraOverviewAnswer> => {
      const res = await apiFetch(
        includeAttest ? "/byra/overview?attest=1" : "/byra/overview",
        { cache: "no-store" },
      );
      if (!res.ok) throw new Error(`GET /byra/overview failed: ${res.status}`);
      return ((await res.json()) as { data: ByraOverviewAnswer }).data;
    },
    // export const dynamic = 'force-dynamic': every visit reads fresh numbers.
    staleTime: 0,
  });
}
