// Stub of Accounted's src/components/bokslut/AnnualReportStudio.tsx (closing.web.01), which the årsredovisning
// page (bookkeeping.web.02) renders: the props kept, rendering throws. Closing replaces it with its port. Row: docs/port/manifest/stubs/bookkeeping.csv.

import type { AnnualReportVersionSummary } from "@/lib/bokslut/arsredovisning/compliance-types";
import { PortStub } from "@/lib/port-stub";

interface AnnualReportStudioProps {
  periodId: string;
  periodStart: string;
  periodEnd: string;
  framework: "k2" | "k3";
  hasUnsavedNarrative: boolean;
  narrativeRevision: string | null;
  onVersionsChanged?: (versions: AnnualReportVersionSummary[]) => void;
  /** Blocking-issue count once the compliance check has loaded, null while loading. */
  onBlockingCountChanged?: (count: number | null) => void;
}

export function AnnualReportStudio(_props: AnnualReportStudioProps): never {
  throw new PortStub(
    "src/components/bokslut/AnnualReportStudio.tsx:AnnualReportStudio",
  );
}
