import { keepPreviousData, queryOptions } from "@tanstack/react-query";
import type { ByraKpiOverview } from "@/lib/byra/kpi";
import { apiFetch } from "@/lib/extensions/api-fetch";

/** GET /byra/kpi (api.teams.page_endpoints): `redirect` is set for a user outside a byrå team. */
export type ByraKpiAnswer =
  | { redirect: string }
  | ({ redirect: null } & ByraKpiOverview);

/**
 * The Nyckeltal overview for the page's own query string, passed through as the page read it
 * (`period`, `companies`): the server resolves the preset and the selection.
 */
export function byraKpiQuery(searchStr: string) {
  const params = new URLSearchParams(searchStr);
  const query = new URLSearchParams();
  for (const key of ["period", "companies"]) {
    for (const value of params.getAll(key)) query.append(key, value);
  }
  const qs = query.toString();
  return queryOptions({
    queryKey: ["byra", "kpi", qs],
    queryFn: async (): Promise<ByraKpiAnswer> => {
      const res = await apiFetch(qs ? `/byra/kpi?${qs}` : "/byra/kpi", {
        cache: "no-store",
      });
      if (!res.ok) throw new Error(`GET /byra/kpi failed: ${res.status}`);
      return ((await res.json()) as { data: ByraKpiAnswer }).data;
    },
    staleTime: 0,
    // A filter change keeps the current numbers on screen (dimmed) while the new ones load.
    placeholderData: keepPreviousData,
  });
}
