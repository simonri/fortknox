import { createContext, type ReactNode, useContext } from "react";
import { markPortStub, PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/agent/AgentSheetProvider.tsx (agent.web.02). The dashboard shell
 * (web_shell.web.01) wraps every page in it and the command palette reads the agent identity from it, so the stub
 * carries the identity the shell hands it and renders its children; the sheet itself comes with the owner.
 */

export interface AgentIdentity {
  displayName: string | null;
  avatarId: string | null;
  isVerified: boolean;
}

export interface OpenAgentSheetArgs {
  intentId: string;
  intentArgs?: Record<string, unknown>;
  contextRef?: string;
  seedUserMessage?: string;
  resumeConversationId?: string;
}

export interface AgentSheetContextValue {
  identity: AgentIdentity;
  /** The sheet comes with the owner: calling it throws. The invoice inbox (integrations_core.web.04) offers it only
   *  to a verified identity, which the stub's default is not. */
  openAgentSheet: (args: OpenAgentSheetArgs) => void;
}

function openAgentSheetStub(_args: OpenAgentSheetArgs): void {
  throw new PortStub(
    "src/components/agent/AgentSheetProvider.tsx:openAgentSheet",
  );
}

const UNVERIFIED: AgentIdentity = {
  displayName: null,
  avatarId: null,
  isVerified: false,
};

const AgentSheetContext = createContext<AgentSheetContextValue | null>(null);

export function AgentSheetProvider({
  children,
  identity = UNVERIFIED,
}: {
  children: ReactNode;
  identity?: AgentIdentity;
  initialPanelPrefs?: unknown;
}) {
  markPortStub(
    "src/components/agent/AgentSheetProvider.tsx:AgentSheetProvider",
  );
  return (
    <AgentSheetContext.Provider
      value={{ identity, openAgentSheet: openAgentSheetStub }}
    >
      {children}
    </AgentSheetContext.Provider>
  );
}

export function useAgentSheet(): AgentSheetContextValue {
  const ctx = useContext(AgentSheetContext);
  if (!ctx) {
    throw new Error("useAgentSheet must be used inside <AgentSheetProvider>");
  }
  return ctx;
}
