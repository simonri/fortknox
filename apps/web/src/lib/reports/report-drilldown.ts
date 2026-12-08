/**
 * Web copies of two functions of Accounted's src/lib/reports/report-drilldown.ts (reports.api.07), verbatim, which
 * ReportDateRange (web_shell.web.02) and report-range-preset.ts call. web_shell.delta.02 turns them from throwing stubs
 * into the functions themselves: the picker reads them on every render and on restoring a custom range. Reports
 * replaces this file with the port.
 */

/** Inclusive window inside one fiscal period; an open end is the period's own. */
export interface DrilldownWindow {
  fromDate?: string;
  toDate?: string;
}

/**
 * True when `range` names at least one bound, both bounds lie inside the
 * period and they are in order: the only windows a drill-down may open on.
 */
export function windowFitsPeriod(
  range: DrilldownWindow,
  periodStart: string,
  periodEnd: string,
): boolean {
  const { fromDate, toDate } = range;
  if (!fromDate && !toDate) return false;
  const inside = (date?: string) =>
    !date || (date >= periodStart && date <= periodEnd);
  if (!inside(fromDate) || !inside(toDate)) return false;
  return !fromDate || !toDate || fromDate <= toDate;
}

/** Two windows cover the same dates, reading an open end as the period's own. */
export function sameWindow(
  a: DrilldownWindow,
  b: DrilldownWindow,
  periodStart: string,
  periodEnd: string,
): boolean {
  return (
    (a.fromDate ?? periodStart) === (b.fromDate ?? periodStart) &&
    (a.toDate ?? periodEnd) === (b.toDate ?? periodEnd)
  );
}
