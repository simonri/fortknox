import { useQuery } from "@tanstack/react-query";
import type { CompanyDashboardContext } from "@/lib/dashboard/context";
import { dashboardContextQuery } from "@/lib/dashboard/query";

/**
 * Which halves of Arkiv the active company has: the web twin of Accounted's src/lib/arkiv/flag.ts
 * isArkivSectionEnabled and isArkivBrainEnabled, read from the dashboard context's navGate, which carries the API's
 * rollout switches (api.arkiv.flag). Null while the context loads; both closed without an active company.
 */
export function useArkivAccess(): { section: boolean; brain: boolean } | null {
  const { data } = useQuery(dashboardContextQuery());
  if (!data) return null;
  const gate = (data as Partial<CompanyDashboardContext>).navGate;
  return {
    section: gate?.arkivEnabled === true,
    brain: gate?.arkivBrainEnabled === true,
  };
}
