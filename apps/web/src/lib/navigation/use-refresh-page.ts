import { useQueryClient } from "@tanstack/react-query";
import { useRouter } from "@tanstack/react-router";
import { useCallback } from "react";

/**
 * router.refresh() where Accounted meant "show me the latest of the page I am on" (the sidebar's link to the current
 * page, the shell's upload): its server page read again. Fortknox's pages read through the query cache, so this
 * refetches the queries in use, the dashboard context among them, with the router's loaders. Resolves when they have
 * answered; a failed read leaves the page as it was.
 */
export function useRefreshPage(): () => Promise<void> {
  const router = useRouter();
  const queryClient = useQueryClient();
  return useCallback(async () => {
    await Promise.allSettled([
      queryClient.invalidateQueries(),
      router.invalidate(),
    ]);
  }, [router, queryClient]);
}
