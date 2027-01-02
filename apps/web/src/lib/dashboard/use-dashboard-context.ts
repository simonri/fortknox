import { useQuery } from "@tanstack/react-query";
import type { DashboardContext } from "./context";
import { dashboardContextQuery } from "./query";

/**
 * The dashboard's context for a page below `_app`: the layout has read it before the page renders, so this is its
 * cache entry. Undefined only outside the layout.
 */
export function useDashboardContext(): DashboardContext | undefined {
  const { data } = useQuery(dashboardContextQuery());
  return data as DashboardContext | undefined;
}
