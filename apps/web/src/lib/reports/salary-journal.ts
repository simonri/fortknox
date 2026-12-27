// Web copy of the report's shapes and groups in src/lib/reports/salary-journal.ts; the builder is
// services/api/src/api/reports/salary_journal.py.
import type { PersonnelCategory } from "@/types";

export interface SalaryJournalRow {
  employeeId: string;
  employeeName: string;
  personnummerLast4: string;
  employmentType: string;
  /** Arbetare or tjänsteman for employment_type 'employee'; null for owners
   *  and board members, whose accounts ignore the category. Booked runs
   *  read the category the booking stamped, unbooked runs the live one. */
  personnelCategory: PersonnelCategory | null;
  periodYear: number;
  periodMonth: number;
  paymentDate: string;
  grossSalary: number;
  taxWithheld: number;
  netSalary: number;
  avgifterAmount: number;
  avgifterRate: number;
  vacationAccrual: number;
  vacationAccrualAvgifter: number;
  totalEmployerCost: number;
  sickDays: number;
  vabDays: number;
  parentalDays: number;
  vacationDaysTaken: number;
  salaryRunStatus: string;
}

export interface SalaryJournalTotals {
  grossSalary: number;
  taxWithheld: number;
  netSalary: number;
  avgifterAmount: number;
  vacationAccrual: number;
  vacationAccrualAvgifter: number;
  totalEmployerCost: number;
}

/**
 * The groups the lönejournal totals by: the two personnel categories (what
 * Fora reads for arbetare and Collectum for tjänstemän), plus owners and
 * board members, who book on their own accounts.
 */
export const SALARY_JOURNAL_GROUPS = [
  "arbetare",
  "tjansteman",
  "company_owner",
  "board_member",
] as const;
export type SalaryJournalGroup = (typeof SALARY_JOURNAL_GROUPS)[number];

export interface SalaryJournalGroupTotals extends SalaryJournalTotals {
  group: SalaryJournalGroup;
  /** Distinct employees in the group over the period. */
  employeeCount: number;
}

export interface SalaryJournalReport {
  rows: SalaryJournalRow[];
  totals: SalaryJournalTotals;
  /** One entry per group with rows, in SALARY_JOURNAL_GROUPS order. */
  groupTotals: SalaryJournalGroupTotals[];
  period: { year: number; monthFrom?: number; monthTo?: number };
}
