/**
 * The salary run's journal lines as the booking and the preview build them: salaryRunDataFromRows over the stored
 * run and roster rows, then buildSalaryRunEntryLines with the run's description and the company's bank account.
 * Pure (no database), so the recording is the four vouchers' lines exactly.
 * Python: api.salary.salary_entries.{salary_run_data_from_rows,build_salary_run_entry_lines,salary_run_description}.
 */

import {
  buildSalaryRunEntryLines,
  type SalaryRosterRow,
  type SalaryRunRow,
  salaryRunDataFromRows,
  salaryRunDescription,
} from "@/lib/salary/salary-entries";

export function salaryRunEntryLines(
  run: SalaryRunRow,
  roster: SalaryRosterRow[],
  bankAccount: string,
): ReturnType<typeof buildSalaryRunEntryLines> {
  return buildSalaryRunEntryLines(
    salaryRunDataFromRows(run, roster),
    salaryRunDescription(run),
    bankAccount,
  );
}
