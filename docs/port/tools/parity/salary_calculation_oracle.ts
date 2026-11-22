/**
 * The salary calculation salary.api.01 ported early: the tax table lookup over the bundled fallback, the engine,
 * the absence derivation, the calendar-day leave deduction and the absence calculator. Pure (no database, no
 * network): the tax rates are built from FALLBACK_TAX_TABLES exactly as tax-tables.ts' getFallbackRates (not
 * exported) builds them, and a throw is recorded as {error: message} so its text is compared too.
 * Python: api.salary.{tax_tables,calculation_engine,derive_absence_line_items,calendar_leave,absence_calculator}.
 */

import {
  calculateParentalLeaveDeduction,
  calculateSjuklon,
  calculateVabDeduction,
  calculateVacationPay,
} from "@/lib/salary/absence-calculator";
import {
  calculateAvgifterRate,
  calculateKarensavdrag,
  calculateSalary,
  calculateVacationAccrual,
  calculateSjuklon as engineSjuklon,
  monthlyBaseSalary,
  prorateBaseSalaryForPeriod,
  type SalaryCalculationInput,
} from "@/lib/salary/calculation-engine";
import {
  type CalendarLeaveInput,
  calendarLeaveDeduction,
} from "@/lib/salary/calendar-leave";
import {
  buildSjukloneperioder,
  type DeriveInput,
  deriveAbsenceLineItems,
  sjukloneperiodGapTolerance,
} from "@/lib/salary/derive-absence-line-items";
import type { PayrollConfig } from "@/lib/salary/payroll-config";
import {
  calculateJamkningTax,
  calculateSidoinkomstTax,
  lookupTaxAmount,
  type TaxTableRate,
} from "@/lib/salary/tax-tables";
import { FALLBACK_TAX_TABLES } from "@/lib/salary/tax-tables-fallback";

function guarded<T>(fn: () => T): T | { error: string } {
  try {
    return fn();
  } catch (err) {
    return { error: err instanceof Error ? err.message : String(err) };
  }
}

/** tax-tables.ts getFallbackRates, which is not exported. */
function fallbackRates(
  year: number,
  tableNumber: number,
  column: number,
): TaxTableRate[] {
  const rows = FALLBACK_TAX_TABLES[year]?.[tableNumber];
  if (!rows || column < 1 || column > 6) return [];
  const colIndex = column + 1;
  return rows.map((row) => {
    const base = {
      tableYear: year,
      tableNumber,
      columnNumber: column,
      incomeFrom: row[0],
      incomeTo: row[1] || 9999999,
    };
    return row[8] === 1
      ? {
          ...base,
          kind: "percent" as const,
          taxPercent: row[colIndex] as number,
        }
      : {
          ...base,
          kind: "amount" as const,
          taxAmount: row[colIndex] as number,
        };
  });
}

export function fallbackTables(): typeof FALLBACK_TAX_TABLES {
  return FALLBACK_TAX_TABLES;
}

export function lookupFallback(
  year: number,
  table: number,
  column: number,
  income: number,
) {
  return guarded(() =>
    lookupTaxAmount(table, column, income, fallbackRates(year, table, column)),
  );
}

export function lookupRates(
  table: number,
  column: number,
  income: number,
  rates: TaxTableRate[],
) {
  return guarded(() => lookupTaxAmount(table, column, income, rates));
}

export function percentageTax(income: number, percentage: number | null) {
  return percentage === null
    ? calculateSidoinkomstTax(income)
    : calculateJamkningTax(income, percentage);
}

export function calculateWithFallback(
  input: SalaryCalculationInput,
  config: PayrollConfig,
  pairs: Array<[number, number]>,
) {
  const year = Number(input.paymentDate.slice(0, 4));
  const rates = pairs.flatMap(([table, column]) =>
    fallbackRates(year, table, column),
  );
  return guarded(() => calculateSalary(input, config, rates));
}

export function baseSalary(input: Parameters<typeof monthlyBaseSalary>[0]) {
  return monthlyBaseSalary(input);
}

export function prorate(
  start: string | undefined,
  end: string | null | undefined,
  periodStart: string | undefined,
  periodEnd: string | undefined,
) {
  return prorateBaseSalaryForPeriod(start, end, periodStart, periodEnd);
}

export function avgifterRate(
  input: SalaryCalculationInput,
  config: PayrollConfig,
  paymentYear: number,
) {
  return calculateAvgifterRate(input, config, paymentYear);
}

export function engineHelpers(
  monthlySalary: number,
  sickDays: number,
  config: PayrollConfig,
  dailyDivisor: number,
) {
  return {
    karensavdrag: calculateKarensavdrag(monthlySalary, config),
    sjuklon: engineSjuklon(monthlySalary, sickDays, config, dailyDivisor),
  };
}

export function vacationAccrual(
  params: Parameters<typeof calculateVacationAccrual>[0],
) {
  return calculateVacationAccrual(params);
}

export function derive(input: DeriveInput) {
  return guarded(() => deriveAbsenceLineItems(input));
}

export function sjukloneperioder(
  dates: string[],
  workdaysPerWeek: number | null | undefined,
) {
  return {
    tolerance: sjukloneperiodGapTolerance(workdaysPerWeek),
    segments: buildSjukloneperioder(dates, workdaysPerWeek),
  };
}

export function calendarLeave(input: CalendarLeaveInput) {
  return guarded(() => calendarLeaveDeduction(input));
}

export function absenceCalculator(
  monthlySalary: number,
  days: number,
  ytd: number,
  config: PayrollConfig,
  aterinsjuknande: boolean,
  dailyDivisor: number,
) {
  return {
    sjuklon: calculateSjuklon(
      monthlySalary,
      days,
      config,
      aterinsjuknande,
      dailyDivisor,
    ),
    vab: calculateVabDeduction(monthlySalary, days, ytd, dailyDivisor),
    parental: calculateParentalLeaveDeduction(
      monthlySalary,
      days,
      ytd,
      dailyDivisor,
    ),
  };
}

export function vacationPay(
  params: Parameters<typeof calculateVacationPay>[0],
) {
  return calculateVacationPay(params);
}
