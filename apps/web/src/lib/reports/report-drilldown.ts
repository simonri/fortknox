import { PortStub } from "@/lib/port-stub";

/**
 * Stubs of Accounted's src/lib/reports/report-drilldown.ts (reports.api.07), which ReportDateRange
 * (web_shell.web.02) calls; reports replaces them with the port.
 */

/** Inclusive window inside one fiscal period; an open end is the period's own. */
export interface DrilldownWindow {
  fromDate?: string;
  toDate?: string;
}

export function windowFitsPeriod(
  _range: DrilldownWindow,
  _periodStart: string,
  _periodEnd: string,
): boolean {
  throw new PortStub("src/lib/reports/report-drilldown.ts:windowFitsPeriod");
}

export function sameWindow(
  _a: DrilldownWindow,
  _b: DrilldownWindow,
  _periodStart: string,
  _periodEnd: string,
): boolean {
  throw new PortStub("src/lib/reports/report-drilldown.ts:sameWindow");
}
