import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/agent-context/atom-labels.ts (agent owns it, agent.api.02): the Swedish names of the
 * assistant's knowledge areas, which AgentSkillsPanel (tenancy.web.01) shows for each atom. The panel only reaches it
 * with atoms read from GET /agent/skills, which agent ports too. Row: docs/port/manifest/stubs/tenancy.csv.
 */
export function atomLabel(_atom: { id: string; title: string }): string {
  throw new PortStub("src/lib/agent-context/atom-labels.ts:atomLabel");
}
