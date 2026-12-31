import { markPortStub } from "@/lib/port-stub";
import type { FabKind } from "@/lib/ui-state/fab-preference";

/**
 * Stub of Accounted's src/components/agent/use-fab-hidden.tsx (agent.web.06), a floating button's own X: the button
 * follows the stored choice (Inställningar > Ditt konto writes it), and the X does nothing until the owner ports it.
 */
export function useFabHidden(
  hidden: boolean,
  _hiddenToast: { title: string; description: string },
  _kind: FabKind = "assistant",
): { effectiveHidden: boolean; hideFab: () => Promise<void> } {
  markPortStub("src/components/agent/use-fab-hidden.tsx:useFabHidden");
  return { effectiveHidden: hidden, hideFab: async () => {} };
}
