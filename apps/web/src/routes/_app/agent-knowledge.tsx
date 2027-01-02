import { createFileRoute } from "@tanstack/react-router";
import { wikiCompany } from "@/lib/agent-context/wiki-company";
import {
  legacyKnowledgeHref,
  wikiDestination,
} from "@/lib/agent-context/wiki-views";
import type { DashboardContext } from "@/lib/dashboard/context";
import { useDashboardContext } from "@/lib/dashboard/use-dashboard-context";
import { useReplaceRedirect } from "@/lib/navigation/redirect";
import { useSearchParams } from "@/lib/navigation/use-search-params";

/**
 * "Vad din agent vet" became the wiki (decided 2026-10-29). Old links and
 * bookmarks keep working: each view lands on its wiki view, and the page
 * itself on the context view where the wiki now starts. For a company with
 * the agent picture on (AGENT_PICTURE_COMPANY_IDS) each view lands where it
 * is there: a row of the picture, or Bokföringsregler for the profile.
 * The forward names where that address ends (wikiDestination), so it is one
 * step also where /wiki itself would lead on.
 */
export const Route = createFileRoute("/_app/agent-knowledge")({
  component: AgentKnowledgeRedirect,
});

function AgentKnowledgeRedirect() {
  const context = useDashboardContext();
  // A repeated ?view= was an array on the server page: the first one counts.
  const view = useSearchParams().get("view");
  useReplaceRedirect(context ? forwardOf(context, view) : null);
  return null;
}

function forwardOf(context: DashboardContext, view: string | null): string {
  const company = wikiCompany(context);
  return wikiDestination(
    legacyKnowledgeHref(view, { picture: company.picture }),
    company,
  );
}
