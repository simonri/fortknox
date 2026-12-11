// Stub of Accounted's src/components/bokslut/AnnualReportStudio.tsx (closing.web.01), which the årsredovisning
// page (bookkeeping.web.02, brought to the pin by bookkeeping.delta.01) renders: the props and the
// AnnualReportComplianceSummary type kept, rendering throws. Closing replaces it with its port. Row:
// docs/port/manifest/stubs/bookkeeping.csv.

import type { ReactNode } from "react";
import type {
  AnnualReportComplianceIssue,
  AnnualReportVersionSummary,
} from "@/lib/bokslut/arsredovisning/compliance-types";
import type { AnnualReportNextAction } from "@/lib/bokslut/arsredovisning/workflow-steps";
import { PortStub } from "@/lib/port-stub";

/** What the page needs from the compliance check to derive the steps. */
export interface AnnualReportComplianceSummary {
  issues: AnnualReportComplianceIssue[];
  signerRosterConfirmed: boolean;
}

interface AnnualReportStudioProps {
  periodId: string;
  periodStart: string;
  periodEnd: string;
  framework: "k2" | "k3";
  hasUnsavedNarrative: boolean;
  narrativeRevision: string | null;
  /**
   * Bumped by the page after a change the server reacts to: adding or
   * removing a signer clears the roster confirmation.
   */
  refreshKey?: number;
  /**
   * The inputs of step 3 (texts, disclosures, notes) and step 4 (board and
   * VD), owned by the page.
   */
  contentSection: ReactNode;
  boardSection: ReactNode;
  /** The "?" beside the step 3 and step 4 headings: each step's intro and § references. */
  contentHelp?: ReactNode;
  boardHelp?: ReactNode;
  /** The next action on the page: only its button gets the primary style. */
  primaryAction: AnnualReportNextAction | null;
  onVersionsChanged?: (versions: AnnualReportVersionSummary[]) => void;
  /** The compliance check once it has loaded, null while loading. */
  onComplianceChanged?: (summary: AnnualReportComplianceSummary | null) => void;
}

export function AnnualReportStudio(_props: AnnualReportStudioProps): never {
  throw new PortStub(
    "src/components/bokslut/AnnualReportStudio.tsx:AnnualReportStudio",
  );
}
