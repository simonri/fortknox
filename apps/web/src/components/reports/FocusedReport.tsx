import { markPortStub } from "@/lib/port-stub";
import type { FiscalPeriod } from "@/types";

/**
 * Stub of src/components/reports/FocusedReport.tsx (reports.web.03) for /reports/$slug (reports.web.01): renders
 * nothing until that chunk replaces this file, with the report views it opens. Row: docs/port/manifest/stubs/reports.csv.
 */
export function FocusedReport(_props: {
  slug: string;
  initialPeriods: FiscalPeriod[];
  initialCompanyId: string | null;
}) {
  markPortStub("src/components/reports/FocusedReport.tsx:FocusedReport");
  return null;
}
