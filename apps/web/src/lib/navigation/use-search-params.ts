import { useRouterState } from "@tanstack/react-router";
import { useMemo } from "react";

/**
 * next/navigation's useSearchParams for TanStack Router: the current URL's raw query string as a read-only
 * URLSearchParams, re-read on every navigation. The raw string, not the router's parsed search object, so a value
 * reads exactly as Next handed it over (`?companies=a,b` is the string "a,b", `?choose=1` the string "1").
 */
export function useSearchParams(): URLSearchParams {
  const searchStr = useRouterState({ select: (s) => s.location.searchStr });
  return useMemo(() => new URLSearchParams(searchStr), [searchStr]);
}

/** next/navigation's usePathname. */
export function usePathname(): string {
  return useRouterState({ select: (s) => s.location.pathname });
}
