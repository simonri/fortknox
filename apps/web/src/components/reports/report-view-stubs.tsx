import type { DateRangeValue } from "@/components/common/ReportDateRange";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stubs of the report views FocusedReport (reports.web.03) opens and later chunks of this module port: each keeps its
 * props and renders nothing, so its report shows the shell alone. The owning chunk writes the view at its own path
 * (lazy-views/<name>.tsx, or beside this file), points FocusedReport's import at it and deletes the stub here. Rows:
 * docs/port/manifest/stubs/reports.csv.
 */
function stub(source: string): null {
  markPortStub(`src/components/reports/${source}`);
  return null;
}

type Period = { periodId: string };
type Ranged = Period & { dateRange: DateRangeValue };

// reports.web.04
export const VatDeclarationView = (_props: { pageTitle?: string }) =>
  stub("lazy-views/VatDeclarationView.tsx:default");

// reports.web.07
export const INK3UnderlagView = (_props: Period) =>
  stub("INK3UnderlagView.tsx:INK3UnderlagView");

// reports.web.08
export const DimensionCrossView = (_props: Ranged) =>
  stub("lazy-views/DimensionCrossView.tsx:default");
export const OssUnderlagView = () =>
  stub("OssUnderlagView.tsx:OssUnderlagView");
