import type { NavGateContext } from "@/lib/navigation/nav-gates";

/**
 * Whether a segment of /skills/[id] is one of an own item's pages: the page
 * that adds an item (ny), an own flow (own-<id>), or own knowledge and an
 * own analysis (egen.<id>). The segments are the ones the links to an own
 * item are built with (components/skills/data.ts: createItemHref,
 * ownItemHref).
 */
export function isOwnItemSegment(segment: string): boolean {
  return (
    segment === "ny" ||
    segment.startsWith("own-") ||
    segment.startsWith("egen.")
  );
}

/**
 * Whether the page at /skills/[id] answers for a company: the one rule for
 * a door that follows the Agenter page's switch.
 *
 * Where the Agenter page is on, every item's page answers. Where it is off
 * and the company has the agent picture, an own item's pages answer
 * (isOwnItemSegment): the picture's Kunskap panel lists the company's own
 * items and links to each one and to the page that adds one. With neither
 * switch on, no page answers.
 *
 * Fortknox: the API reads both switches for the company (isAgentsPageEnabled
 * is api.agent.skills.flag) and answers them in the dashboard context's
 * navGate.
 */
export function isAgentItemPageEnabled(
  gate: Pick<NavGateContext, "agentsEnabled" | "agentPictureEnabled">,
  segment: string,
): boolean {
  if (gate.agentsEnabled) return true;
  return isOwnItemSegment(segment) && gate.agentPictureEnabled === true;
}
