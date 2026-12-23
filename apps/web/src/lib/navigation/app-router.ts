import { useQueryClient } from "@tanstack/react-query";
import { useRouter } from "@tanstack/react-router";
import { useMemo } from "react";
import { dashboardContextQuery } from "@/lib/dashboard/query";
import { warmRoute } from "@/lib/navigation/warm-route";

export interface AppRouter {
  push: (href: string) => void;
  replace: (href: string, options?: { scroll?: boolean }) => void;
  refresh: () => void;
  prefetch: (href: string) => void;
}

/**
 * next/navigation's useRouter for the components ported from Accounted (tenancy.web.01's settings sections first):
 * push and replace take Accounted's string hrefs (query strings and hashes kept) onto the history, and refresh
 * re-reads what the server layout rendered. In Next, router.refresh() re-ran the dashboard layout (the company
 * context, the nav, the settings row it seeded); here that is GET /dashboard/context, so refresh invalidates that
 * query and the router's loaders. Replace keeps the scroll position, as `{ scroll: false }` asked of Next (TanStack's
 * history never scrolls on its own).
 */
export function useAppRouter(): AppRouter {
  const router = useRouter();
  const queryClient = useQueryClient();
  return useMemo(
    () => ({
      push: (href: string) => router.history.push(href),
      replace: (href: string) => router.history.replace(href),
      refresh: () => {
        void queryClient.invalidateQueries({
          queryKey: dashboardContextQuery().queryKey,
        });
        void router.invalidate();
      },
      prefetch: (href: string) => warmRoute(router, href),
    }),
    [router, queryClient],
  );
}
