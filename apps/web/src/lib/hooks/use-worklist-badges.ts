import {
  keepPreviousData,
  type QueryClient,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { useCallback, useEffect } from "react";
import { apiFetch } from "@/lib/extensions/api-fetch";

/**
 * Accounted's src/lib/hooks/use-worklist-badges.ts (web_shell.web.03, at f55bc8614 by web_shell.delta.03).
 *
 * Fortknox: SWR becomes TanStack Query under the same key (`['worklist-badges', companyId]`), with the SWR options
 * mapped one to one (WORKLIST_BADGES_QUERY_OPTIONS). The counts come from GET /worklist/badges (Accounted's
 * /api/worklist/badges), which is agent's route (agent.api.15): until it lands the read fails and the badges stay 0,
 * as a failed read leaves them at the pin.
 */
export interface WorklistBadges {
  /**
   * Agent-staged operations awaiting review, the Agentförslag row: the Att
   * göra predicate (lib/worklist countPendingOperations), so the daily
   * batches and system suggestions, rows of their own, are left out.
   */
  pendingOperations: number;
  /**
   * Documents waiting in Inkorg, the Inkorg row: the Att göra predicate
   * (countInboxDocuments with the pairing read), so a receipt riding on its
   * invoice is one item, as on the page.
   */
  inbox: number;
}

const BADGES_KEY = "worklist-badges";

/** A return to the tab or a navigation re-reads the counts only when the last answer is this old. */
export const BADGES_STALE_MS = 15_000;
/** Backstop while the tab stays visible; a hidden tab never polls. */
export const BADGES_REFRESH_MS = 60_000;
/** Trailing debounce for refreshWorklistBadges: a bulk booking or bank sync emits one event per row. */
export const BADGES_BURST_MS = 400;

/**
 * The badges used to be kept live by three Supabase Realtime subscriptions
 * per open tab (transactions, skattekonto_transactions, pending_operations).
 * Every open dashboard tab, visible or not, kept the Realtime WAL poller
 * running and added an RLS check per published change; that poll was the
 * single biggest database consumer. Three head-count queries when the tab
 * is looked at cost a fraction of that. The list pages that do hold a live
 * channel (Transaktioner, Granskning) call refreshWorklistBadges() from it,
 * so the badge still follows changes instantly where the user is working.
 *
 * Fortknox: SWR's options as TanStack's. revalidateOnFocus, whose focus event covers both window focus and the tab
 * becoming visible, is refetchOnWindowFocus (TanStack's focus manager listens to visibilitychange); the focus
 * throttle and dedupe window are the staleTime; refreshWhenHidden is refetchIntervalInBackground; a paused query
 * waits out an offline spell (refreshWhenOffline: false); keepPreviousData is the placeholder.
 */
export const WORKLIST_BADGES_QUERY_OPTIONS = {
  refetchOnWindowFocus: true,
  staleTime: BADGES_STALE_MS,
  refetchOnReconnect: true,
  refetchInterval: BADGES_REFRESH_MS,
  refetchIntervalInBackground: false,
  // Never blank a badge while a refresh is in flight.
  placeholderData: keepPreviousData,
} as const;

function isBadgesKey(key: unknown): boolean {
  return Array.isArray(key) && key[0] === BADGES_KEY;
}

// The client of the mounted badges. SWR's global mutate reached a module-level cache; TanStack's lives on the app's
// QueryClient, which useWorklistBadges hands here. With no badges mounted there is nothing to refresh.
let badgesClient: QueryClient | null = null;
let burst: ReturnType<typeof setTimeout> | null = null;

/**
 * Re-read the nav badge counts (bypasses the dedupe window) once a burst of
 * calls has gone quiet for BADGES_BURST_MS, so a bulk change of 500 rows is
 * one refresh, not 500. Called by the list pages whose own realtime channel
 * saw a change that moves a count. Client-only: it touches the query cache.
 */
export function refreshWorklistBadges(): void {
  if (burst) clearTimeout(burst);
  burst = setTimeout(() => {
    burst = null;
    void badgesClient?.invalidateQueries({
      predicate: (query) => isBadgesKey(query.queryKey),
    });
  }, BADGES_BURST_MS);
}

const lastFetchedAt = new Map<string, number>();

/**
 * Whether a navigation should re-read: the last answer is at least
 * BADGES_STALE_MS old. Never fetched means the query's own mount fetch is on
 * its way, so a nudge then would only double it.
 */
export function badgesAreStale(
  lastAt: number | undefined,
  now: number,
): boolean {
  return lastAt !== undefined && now - lastAt >= BADGES_STALE_MS;
}

/**
 * Client-side nav badge counts (Stil v3: Agentförslag and Inkorg only). They
 * load after mount from /api/worklist/badges, which runs the same predicates
 * as Att göra so the menu and the home page never disagree, and refresh on
 * return to the tab, on navigation (when stale), on a 60 s backstop while
 * visible, and on demand from the live list pages.
 */
export function useWorklistBadges(companyId: string | null | undefined) {
  const queryClient = useQueryClient();
  useEffect(() => {
    badgesClient = queryClient;
  }, [queryClient]);

  const { data, refetch } = useQuery<WorklistBadges>({
    queryKey: [BADGES_KEY, companyId ?? null],
    queryFn: async () => {
      const res = await apiFetch("/worklist/badges");
      lastFetchedAt.set(companyId as string, Date.now());
      // A failed read keeps the last counts (keepPreviousData) rather than
      // blanking the menu; the query retries on the next trigger.
      if (!res.ok) throw new Error(`worklist badges ${res.status}`);
      const body = (await res.json()) as {
        data: { pending_operations: number; inbox: number };
      };
      return {
        pendingOperations: body.data.pending_operations,
        inbox: body.data.inbox,
      };
    },
    enabled: Boolean(companyId),
    ...WORKLIST_BADGES_QUERY_OPTIONS,
  });

  // SWR's bound mutate on a null key (no company) was a no-op; TanStack's refetch ignores `enabled: false`, so
  // refresh does nothing until there is a company.
  const refresh = useCallback(
    () => (companyId ? refetch() : Promise.resolve(undefined)),
    [companyId, refetch],
  );

  // Navigation: re-read only when the counts are older than the stale
  // window, so moving between pages does not fire three queries per click.
  const nudge = useCallback(() => {
    if (!companyId) return;
    if (badgesAreStale(lastFetchedAt.get(companyId), Date.now()))
      void refetch();
  }, [companyId, refetch]);

  return {
    pendingOperations: data?.pendingOperations ?? 0,
    inbox: data?.inbox ?? 0,
    // Stable while the company stays the same, so consumers can list it in
    // effect deps without re-subscribing on every render.
    refresh,
    nudge,
  };
}
