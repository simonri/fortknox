import { createFileRoute } from "@tanstack/react-router";
import { wikiCompany } from "@/lib/agent-context/wiki-company";
import {
  pictureHrefOfView,
  wikiDestination,
} from "@/lib/agent-context/wiki-views";
import type { DashboardContext } from "@/lib/dashboard/context";
import { useDashboardContext } from "@/lib/dashboard/use-dashboard-context";
import { useReplaceRedirect } from "@/lib/navigation/redirect";
import { useSearchParams } from "@/lib/navigation/use-search-params";

/**
 * The old "Assistenten" settings page. Its panels are views of the wiki
 * (Bokföringsprofil, Minne) and its one switch, the floating assistant
 * button, is a row of Ditt konto, so the route only forwards old links
 * (product decision 2026-11-16). Byrå scope (?ctx=byra) forwards the same
 * way: the panels always showed the active company, never the byrå.
 *
 * For a company with the agent picture on (AGENT_PICTURE_COMPANY_IDS) each
 * link forwards to where that view is there (pictureHrefOfView): a row of
 * the picture, or Bokföringsregler for the profile. Every forward names
 * where its address ends (wikiDestination), so it is one step also where
 * /wiki itself would lead on.
 *
 * Fortknox: getDashboardCompanyId() and isAgentsPageEnabled(companyId) are the dashboard context's companyId and
 * `navGate.agentsEnabled` (GET /dashboard/context; the layout has already read it, so this is its cache entry).
 */
export const Route = createFileRoute("/_app/settings/assistant")({
  component: AssistantSettingsPage,
});

function AssistantSettingsPage() {
  const context = useDashboardContext();
  // A repeated ?view= is an array on the server page: the first one counts.
  const view = useSearchParams().getAll("view")[0];
  const destination = context ? forwardOf(context, view) : null;
  useReplaceRedirect(destination);
  return null;
}

function forwardOf(
  context: DashboardContext,
  view: string | undefined,
): string {
  const agentsEnabled =
    context.shell === "company" ? context.navGate.agentsEnabled : false;
  const company = wikiCompany(context);
  if (company.picture) {
    return wikiDestination(
      pictureHrefOfView(
        view === "memory" ? "memory" : view === "skills" ? "skills" : "map",
      ),
      company,
    );
  }
  if (view === "memory") return wikiDestination("/wiki?view=memory", company);
  if (view === "skills") {
    return agentsEnabled
      ? "/skills"
      : wikiDestination("/wiki?view=skills", company);
  }
  return wikiDestination("/wiki?view=map", company);
}
