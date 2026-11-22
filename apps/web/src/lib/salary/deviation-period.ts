/**
 * Avvikelseperiod: the calendar window a salary run reads its deviations
 * (absence days, worked days, shift premiums) from. The pure part of
 * src/lib/salary/deviation-period.ts the payslip calendar needs; the server
 * port (resolver, overlap guard, validation) is api.salary.deviation_period.
 *
 * The window is snapshotted on the run (salary_runs.deviation_period_start
 * / _end). NULL columns mean "the pay month itself", which is exactly what
 * every run created before the columns existed meant.
 */

export interface DateWindow {
  /** ISO date, inclusive. */
  start: string;
  /** ISO date, inclusive. */
  end: string;
}

/** First and last day of a calendar month, ISO dates. */
export function monthWindow(year: number, month: number): DateWindow {
  const start = `${year}-${String(month).padStart(2, "0")}-01`;
  const end = new Date(Date.UTC(year, month, 0)).toISOString().slice(0, 10);
  return { start, end };
}

export interface RunDeviationSource {
  period_year: number;
  period_month: number;
  deviation_period_start?: string | null;
  deviation_period_end?: string | null;
}

/**
 * The effective window of an existing run. Stored bounds win; runs without
 * them (every run created before the columns existed) read the pay month.
 */
export function runDeviationWindow(run: RunDeviationSource): DateWindow {
  if (run.deviation_period_start && run.deviation_period_end) {
    return { start: run.deviation_period_start, end: run.deviation_period_end };
  }
  return monthWindow(run.period_year, run.period_month);
}
