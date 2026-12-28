// Port of getAgiPaymentDueDate and getAgiPaymentDeadlineForPeriod of Accounted's src/lib/tax/deadline-config.ts for
// the salary run page; the rest of the file is the server's (tax.api.02). The day comes from the file's two configs
// ('arbetsgivardeklaration', and 'skatteinbetalning' above the SEK 40M VAT taxable base), reduced to the one period.
// Also the monthly case of getVatDeadlineForPeriod, the only one lib/vat/period-defaults.ts asks for (reports.web.03),
// and what places a räkenskapsår, for the momsdeklaration's page (reports.web.04): fiscalYearForDeadlines,
// fiscalYearsEndingIn, fiscalYearEndMonthIn, fiscalYearEndMonthOn and getFiscalYearLabel.
import { nextFiscalYearRange } from "@/lib/bookkeeping/suggest-fiscal-period";
import { isDeclaredFirstFiscalYearName } from "@/lib/company/compute-fiscal-period";
import {
  fiscalYearLockedToCalendar,
  isEntityType,
} from "@/lib/company/entity-type";
import { getNextBankingDay } from "@/lib/tax/swedish-holidays";
import type { EntityType } from "@/types";

interface AgiPaymentSettings {
  vat_registered: boolean;
  vat_taxable_base_over_40m: boolean;
}

/**
 * The raw statutory day the tax and employer contributions declared in one
 * month's AGI must be on the skattekonto (62 kap. 3 § SFL): the 12th of the
 * following month (17th in January and August), or, for an employer above the
 * SEK 40M VAT taxable base who files on the 26th, the 12th (17th in January).
 * Month is 0-indexed. Banking-day adjustment is left to callers.
 */
export function getAgiPaymentDeadlineForPeriod(
  year: number,
  month: number,
  settings: AgiPaymentSettings,
): { day: number; month: number; year: number } | null {
  if (month < 1 || month > 12) return null;
  const storforetag =
    settings.vat_registered && settings.vat_taxable_base_over_40m;
  const deadlineMonth = month % 12;
  // The 17 August exception applies to the small-company schedule only.
  const late = deadlineMonth === 0 || (deadlineMonth === 7 && !storforetag);
  return {
    day: late ? 17 : 12,
    month: deadlineMonth,
    year: month === 12 ? year + 1 : year,
  };
}

/**
 * The day (YYYY-MM-DD) one AGI period's tax and employer contributions must be
 * on the skattekonto: getAgiPaymentDeadlineForPeriod moved to the first
 * banking day on or after it, as a förfallodag on a weekend or holiday moves
 * to the next banking day.
 */
export function getAgiPaymentDueDate(
  year: number,
  month: number,
  settings: AgiPaymentSettings,
): string | null {
  const instance = getAgiPaymentDeadlineForPeriod(year, month, settings);
  if (!instance) return null;
  // Local noon: the day never shifts whatever the process time zone is.
  const due = getNextBankingDay(
    new Date(instance.year, instance.month, instance.day, 12),
  );
  return `${due.getFullYear()}-${String(due.getMonth() + 1).padStart(2, "0")}-${String(due.getDate()).padStart(2, "0")}`;
}

/**
 * Resolve the raw statutory VAT filing date for one monthly reporting period
 * (period 1-12; the month in the answer is 0-indexed).
 * Banking-day adjustment is deliberately left to callers.
 */
export function getVatDeadlineForPeriod(
  _periodType: "monthly",
  year: number,
  period: number,
  settings: { vat_taxable_base_over_40m: boolean },
): { day: number; month: number; year: number } | null {
  if (period < 1 || period > 12) return null;

  const month = period - 1;
  const monthOffset = settings.vat_taxable_base_over_40m ? 1 : 2;
  const deadlineMonth = (month + monthOffset) % 12;
  const deadlineYear = year + Math.floor((month + monthOffset) / 12);
  const day = settings.vat_taxable_base_over_40m
    ? 26
    : deadlineMonth === 0 || deadlineMonth === 7
      ? 17
      : 12;

  return { day, month: deadlineMonth, year: deadlineYear };
}

export interface FiscalYearForDeadlines {
  start: string;
  end: string;
  /**
   * The company was created in this räkenskapsår and said it was its first
   * (isDeclaredFirstFiscalYearName): no year came before it, kept here or
   * elsewhere.
   */
  declaredFirst?: boolean;
}

/** The fiscal_periods columns a FiscalYearForDeadlines is read from. */
export interface FiscalPeriodRowForDeadlines {
  name: string | null;
  period_start: string;
  period_end: string;
}

/** One fiscal_periods row as the deadline schedule reads it. */
export function fiscalYearForDeadlines(
  row: FiscalPeriodRowForDeadlines,
): FiscalYearForDeadlines {
  return {
    start: row.period_start,
    end: row.period_end,
    ...(isDeclaredFirstFiscalYearName(row.name) ? { declaredFirst: true } : {}),
  };
}

/** A räkenskapsår a yearly deadline is computed from. */
export interface DeadlineFiscalYear {
  /** Calendar year the räkenskapsår ends in. */
  endYear: number;
  /** Month (1-12) it ends in, on the month's last day (BFL 3 kap.). */
  endMonth: number;
  /** First day, YYYY-MM-DD. */
  start: string;
}

/**
 * The räkenskapsår label a yearly deadline carries as its tax_period and
 * title: `YYYY` for a calendar year, `YYYY-1/YYYY` for a broken one. Keyed
 * by the calendar year the räkenskapsår ENDS in, like every yearly VAT
 * period in the app.
 */
export function getFiscalYearLabel(
  fiscalYearEndMonth: number,
  fiscalYearEndYear: number,
): string {
  return fiscalYearEndMonth === 12
    ? `${fiscalYearEndYear}`
    : `${fiscalYearEndYear - 1}/${fiscalYearEndYear}`;
}

function boundToCalendarYear(settings: {
  entity_type?: EntityType | string | null;
}): boolean {
  return (
    isEntityType(settings.entity_type) &&
    fiscalYearLockedToCalendar(settings.entity_type)
  );
}

/**
 * Month (1-12) the company's räkenskapsår ends, or null when it cannot be
 * known. A form bound to the calendar year (enskild firma, BFL 3 kap 1 §)
 * ends in December whatever fiscal_year_start_month says; every other form
 * ends the month before its configured start month.
 *
 * Helårsmoms is declared per beskattningsår, which is the räkenskapsår
 * (SFL 26 kap 10-11 §§), so this month is what places a yearly VAT period:
 * the generator's label, the filing record's key and the period's last day.
 */
function fiscalYearEndMonthFor(settings: {
  entity_type?: EntityType | string | null;
  fiscal_year_start_month?: number | null;
}): number | null {
  if (boundToCalendarYear(settings)) return 12;
  const start = settings.fiscal_year_start_month;
  if (start == null || !Number.isInteger(start) || start < 1 || start > 12)
    return null;
  return start === 1 ? 12 : start - 1;
}

const ISO_DATE = /^\d{4}-\d{2}-\d{2}$/;

function isoDate(year: number, month: number, day: number): string {
  return `${year}-${String(month).padStart(2, "0")}-${String(day).padStart(2, "0")}`;
}

/** Last day of a 1-12 month. */
function lastDayOfMonth(year: number, month: number): number {
  return new Date(year, month, 0).getDate();
}

/** The date `days` days from a YYYY-MM-DD date. */
function shiftIsoDate(iso: string, days: number): string {
  const [year, month, day] = iso.split("-").map(Number);
  const date = new Date(year, month - 1, day + days);
  return isoDate(date.getFullYear(), date.getMonth() + 1, date.getDate());
}

/** First day of the twelve-month räkenskapsår ending on `end`. */
function twelveMonthStart(end: string): string {
  const [year, month] = end.split("-").map(Number);
  return month === 12 ? isoDate(year, 1, 1) : isoDate(year - 1, month + 1, 1);
}

/** The settings that place a company's räkenskapsår. */
type FiscalCalendar = {
  fiscal_years?: readonly FiscalYearForDeadlines[] | null;
} & Parameters<typeof fiscalYearEndMonthFor>[0];

function recordedFiscalYears(
  settings: FiscalCalendar,
): FiscalYearForDeadlines[] {
  return (settings.fiscal_years ?? [])
    .filter(
      (fy) =>
        ISO_DATE.test(fy.start) && ISO_DATE.test(fy.end) && fy.start <= fy.end,
    )
    .sort((a, b) => (a.start < b.start ? -1 : a.start > b.start ? 1 : 0));
}

/**
 * The räkenskapsår ending in any of `endYears`, which is what every yearly
 * deadline (årsstämma, årsredovisning, INK2/INK3, helårsmoms,
 * fyllnadsinbetalning) is computed from:
 *
 * 1. Every recorded fiscal period is a räkenskapsår, whatever its length: a
 *    first year may be shorter than twelve months or extended up to 18
 *    (BFL 3 kap.), so its own end date counts, not one derived from
 *    fiscal_year_start_month.
 * 2. Before the first recorded period, only the year ending the day before
 *    it can exist, and only when the first one starts on the 1st. A
 *    räkenskapsår starts mid-month only when bokföringsskyldigheten begins
 *    (BFL 3 kap. 1 and 3 §§), so a first period starting mid-month has no
 *    predecessor. One starting on the 1st may follow years kept elsewhere;
 *    that year's obligations are real and stay, unless the company declared
 *    the period its first räkenskapsår (declaredFirst).
 * 3. Where nothing is recorded after a recorded year, the next years chain
 *    from it (nextFiscalYearRange): the years not created yet, and a gap
 *    between two recorded years. One that would run into a recorded period
 *    never existed. A year is re-laid by recording it, not by the setting.
 *
 * Without recorded periods this is the twelve-month schedule from
 * fiscal_year_start_month alone.
 */
export function fiscalYearsEndingIn(
  endYears: readonly number[],
  settings: FiscalCalendar,
): DeadlineFiscalYear[] {
  const recorded = recordedFiscalYears(settings);
  const found = new Map<string, DeadlineFiscalYear>();
  const add = (end: string, start: string) => {
    const [year, month] = end.split("-").map(Number);
    const key = end.slice(0, 7);
    if (endYears.includes(year) && !found.has(key)) {
      found.set(key, { endYear: year, endMonth: month, start });
    }
  };

  if (recorded.length === 0) {
    const endMonth = fiscalYearEndMonthFor(settings) ?? 12;
    for (const endYear of endYears) {
      const end = isoDate(endYear, endMonth, lastDayOfMonth(endYear, endMonth));
      add(end, twelveMonthStart(end));
    }
  }

  for (const fy of recorded) add(fy.end, fy.start);

  const first = recorded[0];
  if (first?.start.endsWith("-01") && !first.declaredFirst) {
    const end = shiftIsoDate(first.start, -1);
    add(end, twelveMonthStart(end));
  }

  const horizon = `${Math.max(...endYears)}-12-31`;
  recorded.forEach((fy, index) => {
    const nextRecorded = recorded[index + 1]?.start ?? null;
    let year = nextFiscalYearRange(fy.end);
    while (
      year.end <= horizon &&
      (nextRecorded === null || year.end < nextRecorded)
    ) {
      add(year.end, year.start);
      year = nextFiscalYearRange(year.end);
    }
  });

  return Array.from(found.values()).sort(
    (a, b) => a.endYear - b.endYear || a.endMonth - b.endMonth,
  );
}

/**
 * Month (1-12) the räkenskapsår named by `year` ends, `year` being the
 * calendar year it ends in: the key of a helårsmoms period. The later one when
 * an omläggning ends two in one calendar year; the settings month when no year
 * ends in `year`; December when that is not configured either.
 *
 * Always December for a form bound to the calendar year, whatever a stored
 * year says: the generator labels that form's helårsmoms by the calendar year
 * (getVatDeadlineForPeriod), so an enskild firma imported on broken years keeps
 * one key for its filing and its deadline row.
 */
export function fiscalYearEndMonthIn(
  year: number,
  settings: FiscalCalendar,
): number {
  if (boundToCalendarYear(settings)) return 12;
  return (
    fiscalYearsEndingIn([year], settings).at(-1)?.endMonth ??
    fiscalYearEndMonthFor(settings) ??
    12
  );
}

/**
 * Month (1-12) the räkenskapsår running on `day` (YYYY-MM-DD) ends. Before the
 * first recorded year and in the rest of a gap no year runs: the settings month,
 * else December. December for a form bound to the calendar year, as in
 * fiscalYearEndMonthIn.
 */
export function fiscalYearEndMonthOn(
  day: string,
  settings: FiscalCalendar,
): number {
  if (boundToCalendarYear(settings)) return 12;
  const year = Number(day.slice(0, 4));
  const running = fiscalYearsEndingIn(
    [year, year + 1, year + 2],
    settings,
  ).find(
    ({ start, endYear, endMonth }) =>
      start <= day &&
      day <= isoDate(endYear, endMonth, lastDayOfMonth(endYear, endMonth)),
  );
  return running?.endMonth ?? fiscalYearEndMonthFor(settings) ?? 12;
}
