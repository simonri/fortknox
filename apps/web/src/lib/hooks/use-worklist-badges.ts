import { worklistBadgesOptions } from "@fortknox/client";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { useCallback } from "react";
import { client } from "@/lib/client";

/**
 * Accounted's src/lib/hooks/use-worklist-badges.ts (web_shell.web.03). The three head counts it ran through Supabase
 * are GET /dashboard/worklist-badges (api.web_shell.worklist); SWR becomes TanStack Query with the reference-data
 * options (no refetch on focus, one background refresh a minute at most, the previous counts kept while a refresh is
 * in flight).
 */
export interface WorklistBadges {
  /**
   * Rows waiting in the Transaktioner inbox: unbooked bank transactions
   * (lib/worklist countUnbookedTransactions) plus unbooked skattekonto rows
   * (countUnbookedSkattekontoRows). The badge sits on /transactions, which
   * lists both, so the number must cover both (#2180).
   */
  uncategorized: number;
  /** Agent-staged operations awaiting review: same predicate as countPendingOperations. */
  pendingOperations: number;
}

/**
 * Client-side nav badge counts. These used to be fetched by the dashboard
 * layout on the critical path of every server navigation; two head-count
 * queries nobody needs before first paint. Now they load (and revalidate)
 * after mount, and the query cache dedupes the realtime-triggered refreshes that
 * previously stampeded during bulk operations.
 *
 * The predicates deliberately mirror lib/worklist/categories.ts so the badge
 * shows the same number as every other "att göra" surface; the API checks
 * membership of the company, and filters on it explicitly.
 */
export function useWorklistBadges(companyId: string | null | undefined) {
  const { data, refetch } = useQuery({
    ...worklistBadgesOptions({
      client,
      query: { company_id: companyId ?? "" },
    }),
    enabled: Boolean(companyId),
    // REFERENCE_SWR_OPTIONS: the realtime channel in DashboardNav keeps these
    // fresh; a refetch on every window focus was three count queries for nothing.
    staleTime: 60_000,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    placeholderData: keepPreviousData,
  });
  const badges = data as WorklistBadges | undefined;
  // Accounted's refresh was SWR's bound mutate on a null key without a company: a no-op. TanStack's refetch ignores
  // `enabled: false` and would ask for company_id= (a 422), so refresh does nothing until there is a company.
  const refresh = useCallback(
    () => (companyId ? refetch() : Promise.resolve(undefined)),
    [companyId, refetch],
  );

  return {
    uncategorized: badges?.uncategorized ?? 0,
    pendingOperations: badges?.pendingOperations ?? 0,
    // Stable while the company stays the same, so consumers can list it in
    // effect deps without re-subscribing on every render.
    refresh,
  };
}
