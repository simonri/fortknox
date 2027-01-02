import { createFileRoute, notFound } from "@tanstack/react-router";
import { InstructionDetail } from "@/components/skills/InstructionDetail";
import { wikiCompany } from "@/lib/agent-context/wiki-company";
import {
  pictureRowHref,
  wikiDestination,
} from "@/lib/agent-context/wiki-views";
import { COMMUNITY_OPEN } from "@/lib/agent-skills/agents";
import { isAgentItemPageEnabled } from "@/lib/agent-skills/flag";
import type { DashboardContext } from "@/lib/dashboard/context";
import { useDashboardContext } from "@/lib/dashboard/use-dashboard-context";
import { useReplaceRedirect } from "@/lib/navigation/redirect";

/** The address segment of a knowledge item: kunskap.<item>, the item as lib/agent-context/wiki-views.ts spells it. */
const KNOWLEDGE_SEGMENT = "kunskap.";

/**
 * /skills/$id: one agent instruction's page (a flow id, own-<uuid>, kunskap.<pack> or community.<slug>). Hidden in production with /skills.
 * For a company with the agent picture on, a knowledge item's address (kunskap.<pack>) leads to the picture with its Kunskap row open on
 * that item's folder, and an own item's pages (ny, own-<uuid>, egen.<uuid>) answer, whatever the Agenter page's own switch says: the
 * picture's Kunskap panel links to them. Every other id answers as it does without the picture (isAgentItemPageEnabled).
 * The forward names where the picture's address ends (wikiDestination), so it is one step also where /wiki itself would lead on.
 *
 * Port of Accounted's src/app/(dashboard)/skills/[id]/page.tsx. The router has decoded the segment already.
 */
export const Route = createFileRoute("/_app/skills/$id")({
  component: AgentInstructionPage,
});

function AgentInstructionPage() {
  const { id } = Route.useParams();
  const context = useDashboardContext();
  const forward = context ? pictureForward(context, id) : null;
  useReplaceRedirect(forward);
  if (!context || forward) return null;
  if (!answers(context, id)) throw notFound();
  return <InstructionDetail segment={id} />;
}

function pictureForward(
  context: DashboardContext,
  segment: string,
): string | null {
  const company = wikiCompany(context);
  if (!company.picture || !segment.startsWith(KNOWLEDGE_SEGMENT)) return null;
  const item = segment.slice(KNOWLEDGE_SEGMENT.length);
  return wikiDestination(pictureRowHref("knowledge", item), company);
}

function answers(context: DashboardContext, segment: string): boolean {
  if (context.shell !== "company") return false;
  if (!isAgentItemPageEnabled(context.navGate, segment)) return false;
  // Community items and author pages wait for the community launch.
  return (
    COMMUNITY_OPEN ||
    !(segment.startsWith("community.") || segment.startsWith("av."))
  );
}
