// Port of getAgiPaymentDueDate and getAgiPaymentDeadlineForPeriod of Accounted's src/lib/tax/deadline-config.ts for
// the salary run page; the rest of the file is the server's (tax.api.02). The day comes from the file's two configs
// ('arbetsgivardeklaration', and 'skatteinbetalning' above the SEK 40M VAT taxable base), reduced to the one period.
// Also the monthly case of getVatDeadlineForPeriod, the only one lib/vat/period-defaults.ts asks for (reports.web.03).
import { getNextBankingDay } from "@/lib/tax/swedish-holidays";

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
