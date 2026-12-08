import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback } from "react";
import type { DashboardContext } from "@/lib/dashboard/context";
import { dashboardContextQuery } from "@/lib/dashboard/query";
import type { UserUiState } from "@/lib/ui-state/client";

type UiStateUpdate =
  | UserUiState
  | ((current: UserUiState | undefined) => UserUiState | undefined);

/**
 * Accounted's src/lib/hooks/use-ui-state.ts (web_shell.web.03).
 *
 * Client-side read of user_preferences.ui_state (nav folds, split-button
 * last-used modes). Pages use this to seed SplitButton's initial mode; writes
 * go through lib/ui-state/client (POST /user/ui-state).
 *
 * Accounted selected the row through Supabase under RLS. Fortknox reads it from
 * GET /dashboard/context, which already carries the caller's ui_state for the
 * shell: the hook shares the dashboard layout's cache entry. Its observer keeps
 * the SWR reference options (REFERENCE_SWR_OPTIONS): the entry counts as fresh
 * for 60 s (dedupingInterval), and a page that mounts the hook after that
 * re-reads it (revalidateIfStale, refetchOnMount's default), so a mode saved
 * with rememberCreateMode seeds SplitButton on a later visit. No focus refetch
 * (the app-wide default).
 *
 * Errors degrade to an empty state: the UI falls back to its defaults.
 *
 * `mutate` is SWR's bound mutate over that entry: a page that stores a choice
 * puts it in the cache too, so coming back to the page within the dedupe
 * window shows it. A value or an updater replaces the context's uiState (an
 * updater given no loaded context changes nothing), then the context is
 * re-read unless `{ revalidate: false }`; no argument only re-reads.
 */
export function useUiState(): {
  uiState: UserUiState | undefined;
  loaded: boolean;
  mutate: (
    next?: UiStateUpdate,
    options?: { revalidate?: boolean },
  ) => Promise<void>;
} {
  const queryClient = useQueryClient();
  const { data, isError } = useQuery({
    ...dashboardContextQuery(),
    staleTime: 60_000,
    select: (body) =>
      ((body as DashboardContext).uiState as UserUiState | null) ?? {},
  });
  const uiState = isError ? {} : data;

  const mutate = useCallback(
    async (next?: UiStateUpdate, options?: { revalidate?: boolean }) => {
      const { queryKey } = dashboardContextQuery();
      if (next !== undefined) {
        queryClient.setQueryData(queryKey, (context) => {
          if (!context) return context;
          const current =
            ((context as DashboardContext).uiState as UserUiState | null) ?? {};
          const value = typeof next === "function" ? next(current) : next;
          return { ...context, uiState: value } as typeof context;
        });
      }
      if (options?.revalidate ?? true)
        await queryClient.invalidateQueries({ queryKey });
    },
    [queryClient],
  );

  return { uiState, loaded: uiState !== undefined, mutate };
}
