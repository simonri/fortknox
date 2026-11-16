import { queryOptions } from "@tanstack/react-query";
import type { ClientOverview } from "@/lib/clients/aggregate";
import { apiFetch } from "@/lib/extensions/api-fetch";

/**
 * GET /byra/overview (api.teams.page_endpoints): fetchClientOverview as the cockpit's server pages read it. `redirect`
 * is set for a user outside a byrå team, whom the pages sent to the dashboard.
 */
export type ByraOverviewAnswer =
  | { redirect: string }
  | ({ redirect: null } & ClientOverview);

export function byraOverviewQuery() {
  return queryOptions({
    queryKey: ["byra", "overview"],
    queryFn: async (): Promise<ByraOverviewAnswer> => {
      const res = await apiFetch("/byra/overview", { cache: "no-store" });
      if (!res.ok) throw new Error(`GET /byra/overview failed: ${res.status}`);
      return ((await res.json()) as { data: ByraOverviewAnswer }).data;
    },
    // export const dynamic = 'force-dynamic': every visit reads fresh numbers.
    staleTime: 0,
  });
}
