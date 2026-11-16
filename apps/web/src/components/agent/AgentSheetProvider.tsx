import { createContext, type ReactNode, useContext } from "react";
import { markPortStub } from "@/lib/port-stub";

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

export interface AgentSheetContextValue {
  identity: AgentIdentity;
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
    <AgentSheetContext.Provider value={{ identity }}>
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
