import { useQuery } from "@tanstack/react-query";
import { createFileRoute } from "@tanstack/react-router";
import { AssistantSettingsContent } from "@/components/settings/sections/AssistantSettingsContent";
import type { DashboardContext } from "@/lib/dashboard/context";
import { dashboardContextQuery } from "@/lib/dashboard/query";
import { useReplaceRedirect } from "@/lib/navigation/redirect";
import { useSearchParams } from "@/lib/navigation/use-search-params";

/**
 * Fortknox: isAgentsPageEnabled(getDashboardCompanyId()) is the dashboard context's `nav.agentsEnabled` (GET
 * /dashboard/context computes it for the active company; the layout has already read it, so this is its cache entry).
 * Without an active company the flag is off, as the API's answer is.
 */
export const Route = createFileRoute("/_app/settings/assistant")({
  component: AssistantSettingsPage,
});

function AssistantSettingsPage() {
  const { data } = useQuery(dashboardContextQuery());
  const context = data as DashboardContext | undefined;
  const agentsEnabled =
    context?.shell === "company" ? context.navGate.agentsEnabled : false;
  const view = useSearchParams().get("view");
  const toSkills = view === "skills" && agentsEnabled;
  useReplaceRedirect(toSkills ? "/skills" : null);
  if (toSkills) return null;
  return <AssistantSettingsContent agentsEnabled={agentsEnabled} />;
}
