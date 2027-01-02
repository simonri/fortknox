import { createFileRoute, notFound } from "@tanstack/react-router";
import { Suspense } from "react";
import { SkillsPage } from "@/components/skills/SkillsPage";
import { wikiCompany } from "@/lib/agent-context/wiki-company";
import {
  pictureRowHref,
  wikiDestination,
} from "@/lib/agent-context/wiki-views";
import { useDashboardContext } from "@/lib/dashboard/use-dashboard-context";
import { useReplaceRedirect } from "@/lib/navigation/redirect";

/**
 * /skills: Agentinstruktioner, hidden in production while it is finished. The kind switch reads ?typ=, hence Suspense.
 * For a company with the agent picture on (AGENT_PICTURE_COMPANY_IDS) the address leads to the picture with its Kunskap
 * row open, whatever the Agenter page's own switch says: the knowledge is listed there, as folders that open in place.
 * The forward names where that address ends (wikiDestination), so it is one step also where /wiki itself would lead on.
 *
 * Port of Accounted's src/app/(dashboard)/skills/page.tsx. Both switches are the menu's gates in GET /dashboard/context.
 */
export const Route = createFileRoute("/_app/skills/")({
  component: AgentInstructionsPage,
});

function AgentInstructionsPage() {
  const context = useDashboardContext();
  const company = context ? wikiCompany(context) : null;
  useReplaceRedirect(
    company?.picture
      ? wikiDestination(pictureRowHref("knowledge"), company)
      : null,
  );
  if (!context || company?.picture) return null;
  if (context.shell !== "company" || !context.navGate.agentsEnabled)
    throw notFound();
  return (
    <Suspense>
      <SkillsPage />
    </Suspense>
  );
}
