import type { ReactNode } from "react";
import type { AiClient } from "@/lib/onboarding/ai-clients";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/app/(dashboard)/hem-first-thing-section.tsx (workspace.web.02), for a person in the
 * first-thing rollout (HEM_FIRST_THING_USER_IDS, nobody by default): renders the usual Hem until it is ported.
 */
export function HemFirstThingSection({
  hem,
}: {
  notices: ReactNode;
  /** Hem as it is without the rollout. */
  hem: ReactNode;
  /** The AI clients this person has connected, to any company. */
  clients: AiClient[];
}) {
  markPortStub(
    "src/app/(dashboard)/hem-first-thing-section.tsx:HemFirstThingSection",
  );
  return hem;
}
