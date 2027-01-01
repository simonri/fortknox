// The browser-visible types of Accounted's src/lib/agent-context/agent-competence.ts. Its read, buildAgentCompetence, runs in the
// API: api.agent.context.agent_competence, behind GET /agent/knowledge.

export type AtomTier = "horizontal" | "vertical" | "modifier";

export interface AgentAtom {
  id: string;
  tier: AtomTier;
  title: string;
  description: string;
  /** horizontal atoms apply to every company; vertical/modifier only when the
   *  composer selected them into this company's profile. */
  active: boolean;
}

export type FactKind = "fact" | "preference" | "pattern" | "correction";
export type FactSource =
  | "composer"
  | "user_taught"
  | "agent_learned"
  | "derived";

export interface AgentFact {
  id: string;
  kind: FactKind;
  content: string;
  source: FactSource;
  is_pinned: boolean;
}

export interface AgentCompetence {
  atoms: AgentAtom[];
  facts: AgentFact[];
  /** Total active facts (before the overview cap), so the count is honest. */
  factsActiveTotal: number;
}
