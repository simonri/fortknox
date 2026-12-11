/**
 * Pure UTC arithmetic on `YYYY-MM-DD` strings.
 *
 * Every helper here is deliberately UTC: accounting dates are calendar dates
 * with no wall-clock component, and doing the arithmetic at `T00:00:00Z`
 * means no DST edge can shift a day. None of these is a substitute for
 * `getSwedishLocalDate()` / `swedishToday()` (Europe/Stockholm), which differ
 * from `todayIsoUtc()` around midnight Swedish time.
 */

/** Add `days` to a `YYYY-MM-DD` string in pure UTC and return `YYYY-MM-DD`. */
export function addDaysIso(iso: string, days: number): string {
  const d = new Date(`${iso}T00:00:00Z`);
  d.setUTCDate(d.getUTCDate() + days);
  return d.toISOString().slice(0, 10);
}

/**
 * Add `months` to a `YYYY-MM-DD` string and return `YYYY-MM-DD`. The day of
 * month clamps to the last day of the target month (2026-03-31 minus one
 * month is 2026-02-28), so a lookback window never overflows into the month
 * after.
 */
export function addMonthsIso(iso: string, months: number): string {
  const [y, m, d] = iso.split("-").map(Number);
  const total = y * 12 + (m - 1) + months;
  const year = Math.floor(total / 12);
  const monthIndex = total - year * 12;
  const lastDay = new Date(Date.UTC(year, monthIndex + 1, 0)).getUTCDate();
  return new Date(Date.UTC(year, monthIndex, Math.min(d, lastDay)))
    .toISOString()
    .slice(0, 10);
}

/** Whole days from `from` to `to` (both `YYYY-MM-DD`); negative when `to` is earlier. */
export function daysBetweenIso(from: string, to: string): number {
  const ms =
    new Date(`${to}T00:00:00Z`).getTime() -
    new Date(`${from}T00:00:00Z`).getTime();
  return Math.round(ms / 86_400_000);
}

/** The UTC calendar date of `d` as `YYYY-MM-DD`. */
export function toIsoDate(d: Date): string {
  return d.toISOString().slice(0, 10);
}

/** Today's UTC calendar date as `YYYY-MM-DD`. */
export function todayIsoUtc(): string {
  return new Date().toISOString().slice(0, 10);
}

/**
 * Today's calendar date in Europe/Stockholm as YYYY-MM-DD. Business dates
 * (order date, delivery date, invoice date) belong to the Swedish calendar
 * day, not UTC: near midnight the UTC date is still yesterday, and a
 * delivery date is also the Riksbanken rate anchor for foreign-currency
 * invoices.
 */
export function todayIsoStockholm(now: Date = new Date()): string {
  return new Intl.DateTimeFormat("sv-SE", {
    timeZone: "Europe/Stockholm",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(now);
}

/**
 * This year and month (1-12) on the Swedish calendar. Accounted's head stockholmYearMonth, verbatim, added ahead of
 * platform's delta (stub row web:apps/web/src/lib/dates/iso.ts stockholmYearMonth): SupportLink dates its messages
 * with it (web_shell.delta.02).
 */
export function stockholmYearMonth(now: Date = new Date()): {
  year: number;
  month: number;
} {
  const today = todayIsoStockholm(now);
  return { year: Number(today.slice(0, 4)), month: Number(today.slice(5, 7)) };
}
