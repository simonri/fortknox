"use client";

import type { ExplicitRule } from "@/lib/agent-context/ledger-context";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/rules/HandWrittenRules.tsx (bookkeeping.web.11), with its props: the rules the
 * company set itself, under the list on /rules for a company with the agent picture on, in the bookkeeping profile's
 * own row (agent's ExplicitRuleRows, agent.web.06). It renders nothing instead of throwing, so a company in the
 * switch keeps the rest of the page; bookkeeping.web.11 replaces this file with the port.
 */
export default function HandWrittenRules(_props: {
  rules: readonly ExplicitRule[];
}) {
  markPortStub("src/components/rules/HandWrittenRules.tsx:default");
  return null;
}
