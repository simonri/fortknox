import { keepPreviousData, queryOptions } from "@tanstack/react-query";
import type { ByraKpiOverview } from "@/lib/byra/kpi";
import type { ByraTasksPageData } from "@/lib/byra/tasks/load";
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

/** GET /byra/tasks (api.teams.page_endpoints): `redirect` is set for a user outside a byrå team. */
export type ByraTasksAnswer =
  | { redirect: string }
  | ({ redirect: null } & ByraTasksPageData);

/** The query keys of the Uppgifter page start with this: invalidating it re-reads every week (router.refresh()). */
export const BYRA_TASKS_QUERY_ROOT = ["byra", "tasks"] as const;

/**
 * The Uppgifter page's data for the URL's `week` (any day of it; this week without it). Keyed on the week only: the
 * view and the owner filter live in the page. Every read is a new object (no structural sharing), as each server
 * render handed ByraTasksView a new `data`: the view lays its own ticks over the data until a new read arrives.
 */
export function byraTasksQuery(week: string | null) {
  return queryOptions({
    queryKey: [...BYRA_TASKS_QUERY_ROOT, week ?? ""],
    queryFn: async (): Promise<ByraTasksAnswer> => {
      const path = week
        ? `/byra/tasks?${new URLSearchParams({ week }).toString()}`
        : "/byra/tasks";
      const res = await apiFetch(path, { cache: "no-store" });
      if (!res.ok) throw new Error(`GET /byra/tasks failed: ${res.status}`);
      return ((await res.json()) as { data: ByraTasksAnswer }).data;
    },
    staleTime: 0,
    structuralSharing: false,
    // A week change keeps the shown week on screen (dimmed) while the next one loads.
    placeholderData: keepPreviousData,
  });
}
