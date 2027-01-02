import type { RoutineChoice, RoutineSent } from "@/lib/agent-skills/routine";
import type { AiClient } from "@/lib/onboarding/ai-clients";
import { markPortStub, PortStub } from "@/lib/port-stub";
import type { ItemKind } from "./hues";

/**
 * Stubs of Accounted's src/components/skills/RoutinePanel.tsx (agent.web.04 part 2), for AgentDetail. The offer renders
 * nothing (it stands on every flow's page), the panel throws.
 */
export function RoutineOffer(_props: {
  client: AiClient;
  disconnected: boolean;
  readOnly: boolean;
  canWrite: boolean;
  onOpen: () => void;
}) {
  markPortStub("src/components/skills/RoutinePanel.tsx:RoutineOffer");
  return null;
}

export function RoutinePanel(_props: {
  run: string;
  name: string;
  item: string;
  kind: ItemKind;
  company: { id: string; name: string };
  onBack: () => void;
  initial?: RoutineChoice | null;
  sent?: RoutineSent | null;
}): never {
  throw new PortStub("src/components/skills/RoutinePanel.tsx:RoutinePanel");
}
