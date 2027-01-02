/**
 * Typed stub of the browser-visible types of Accounted's src/lib/agent-context/agent-competence.ts (agent owns it,
 * agent.api.02): the unions the settings memory and skills panels (tenancy.web.01) type their rows with. Copied as
 * the TS spells them; agent replaces this file with its port. Row: docs/port/manifest/stubs/tenancy.csv.
 */

export type AtomTier = "horizontal" | "vertical" | "modifier";

export type FactKind = "fact" | "preference" | "pattern" | "correction";
export type FactSource =
  | "composer"
  | "user_taught"
  | "agent_learned"
  | "derived";
