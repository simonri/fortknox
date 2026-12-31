import type { VatDeadlineLine } from "@/lib/onboarding/checklist";
import { markPortStub } from "@/lib/port-stub";
import type { ProviderName } from "@/lib/providers/types";
import type { InitialSetupState } from "@/types";

/** lib/onboarding/checklist.ts SkippableSetupStep. */
export type SkippableSetupStep = "skatteverket" | "receipts" | "claude";

/** The last SIE reconciliation sweep's outcome. */
export interface SieSweepOutcome {
  auto_linked: number;
  suggested: number;
  unmatched: number;
  errors: number;
}

export interface NewUserChecklistProps {
  initialState: InitialSetupState;
  className?: string;
  hasBookkeepingImported?: boolean;
  hasBankConnected?: boolean;
  hasSkatteverketConnected?: boolean;
  skvOmbudEnabled?: boolean;
  skvOmbudWaiting?: boolean;
  hasInboxItems?: boolean;
  hasMcpKey?: boolean;
  skippedSteps?: SkippableSetupStep[];
  vatLine?: VatDeadlineLine;
  sieSweep?: SieSweepOutcome | null;
  unfinishedConnect?: { provider: ProviderName } | null;
}

/**
 * Stub of Accounted's src/components/onboarding/NewUserChecklist.tsx (onboarding.web.01), mounted by Hem
 * (workspace.web.01): renders nothing until the owner ports it.
 */
export default function NewUserChecklist(_props: NewUserChecklistProps) {
  markPortStub("src/components/onboarding/NewUserChecklist.tsx:default");
  return null;
}
