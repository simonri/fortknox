// The types of src/lib/reports/vacation-liability.ts, web copy; the report itself is services/api/src/api/reports/vacation_liability.py.
import type { VacationLiabilityChangeAccount } from "@/lib/salary/account-mapping";

export interface VacationLiabilityRow {
  employeeId: string;
  employeeName: string;
  personnummerLast4: string;
  vacationRule: string;
  /** First day of employment (employees.employment_start), which the computed liability's days start from. */
  employmentStart: string;
  /** Paid semesterdagar (Semesterlagen 4 §), as are taken, remaining and saved. */
  vacationDaysEntitled: number;
  vacationDaysTaken: number;
  vacationDaysRemaining: number;
  /** The remaining paid days as days off at the employee's current schedule
   *  (20 days off for 25 paid at four days a week, Semesterlagen 12 a §);
   *  null at five days a week or more, where the two are the same. */
  vacationDaysOffRemaining: number | null;
  vacationDaysSaved: number;
  accruedAmount: number; // Account 2920 (booked specification)
  accruedAvgifter: number; // Account 2940 (booked specification)
  /** The day-valued liability on the date (computeVacationLiability). */
  computedLiability: number;
  computedAvgifter: number;
  /** Days the computed liability prices per day, and what one is worth. */
  liabilityDays: number;
  dayValue: number;
  /** Sammalöneregeln: unpaid semesterlön on rörliga lönedelar. */
  variablePay: number;
  /** Procentregeln, statutory basis: semesterlön earned so far this intjänandeår. */
  earningPay: number;
  /** Procentregeln without the earning year's payslips in Accounted: the day value is estimated from today's pay. */
  dayValueEstimated: boolean;
  avgifterRate: number;
  /** Förskottsskuld SEK from the cutover opening row (Semesterlagen 29 a §):
   *  a receivable on the employee, shown as its own figure and never netted
   *  into the 2920/2940 liability that bokslut and reconciliation book. */
  advanceVacationDebt: number;
  totalLiability: number; // 2920 + 2940 (the booked liability)
  netLiability: number; // totalLiability - förskottsskuld (information only)
  /** Where a change of this employee's 2920 share books: 7090 arbetare,
   *  7290 everyone else (vacationLiabilityChangeAccount). */
  liabilityChangeAccount: VacationLiabilityChangeAccount;
}

export interface VacationLiabilityReport {
  rows: VacationLiabilityRow[];
  totals: {
    accruedAmount: number; // Sum for account 2920
    accruedAvgifter: number; // Sum for account 2940
    advanceVacationDebt: number;
    totalLiability: number;
    netLiability: number;
    computedLiability: number;
    computedAvgifter: number;
    /** computedLiability + computedAvgifter */
    computedTotal: number;
  };
  asOfDate: string;
  /** The vacation year the day columns describe (contains asOfDate). */
  vacationYearStart: string;
  /** The closed vacation year the SEK starts from, or null before any close. */
  closedYear: { start: string; end: string } | null;
  /** The latest remeasurement the SEK starts from, when it is later than the close. */
  remeasuredAt: string | null;
}

/** Booked 2920/2940 next to the report, so a difference is visible. */
export interface VacationLiabilityCheck {
  booked2920: number;
  booked2940: number;
  /** Booked minus report: nonzero means something other than the salary
   * runs and vacation-year closes moved the account. */
  difference2920: number;
  difference2940: number;
  /** Computed liability minus booked: positive when the books hold too
   * little. What a remeasurement on the date would book. */
  computedDifference2920: number;
  computedDifference2940: number;
  computedDifferenceTotal: number;
}
