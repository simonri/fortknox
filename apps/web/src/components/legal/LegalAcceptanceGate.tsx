import { markPortStub } from "@/lib/port-stub";

/** lib/legal/acceptance.ts AcceptanceState, as GET /dashboard/context answers it. */
export interface AcceptanceState {
  /** Documents not accepted at their current acceptanceVersion. Empty: nothing to ask. */
  pending: string[];
  /** user_preferences.analytics_consent: null when never asked. */
  analyticsConsent: boolean | null;
}

/**
 * Stub of Accounted's src/components/legal/LegalAcceptanceGate.tsx (workspace.web.02), mounted by every dashboard
 * shell (web_shell.delta.01): renders nothing (no acceptance prompt) until the owner ports it.
 */
export function LegalAcceptanceGate(_props: {
  state: AcceptanceState;
  pathname: string;
  company: { id: string; name: string } | null;
  role: string | null;
  isSandbox?: boolean;
  isAnonymous?: boolean;
}) {
  markPortStub(
    "src/components/legal/LegalAcceptanceGate.tsx:LegalAcceptanceGate",
  );
  return null;
}
