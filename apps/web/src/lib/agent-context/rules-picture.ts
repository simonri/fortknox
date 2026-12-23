import { markPortStub } from "@/lib/port-stub";
import type { ExplicitRule } from "./ledger-context";
import type { ProfileFacts } from "./profile-line";

/**
 * What /rules adds for a company with the agent picture on: the facts of the
 * sentence above the list and the rules the company set itself.
 */
export interface RulesPicture {
  facts: ProfileFacts;
  rules: ExplicitRule[];
}

/**
 * Stub of the API door for the server reads of Accounted's src/app/(dashboard)/rules/page.tsx pictureParts: the
 * AGENT_PICTURE_COMPANY_IDS gate, the invoicer refusal before any read, readProfileFacts (agent.api.15,
 * src/lib/agent-context/profile-line.ts) and readWrittenRules (agent.api.02, src/lib/agent-context/ledger-context.ts),
 * a failed rules read logged and answered as no rules. Null when the picture is off for the active company or there
 * is none. The page calls it on every render, so the stub does not throw: it answers null, the page every company
 * outside the switch gets (the switch is unset by default). agent.api.15 replaces the body with the read of its door.
 */
export async function readRulesPicture(): Promise<RulesPicture | null> {
  markPortStub(
    "src/lib/agent-context/profile-line.ts:readProfileFacts+src/lib/agent-context/ledger-context.ts:readWrittenRules (the /rules picture read)",
  );
  return null;
}
