// Web copy of Accounted's src/lib/transactions/salary-run-payouts.ts (banking.api.19): the shape POST /transactions/suggest-categories answers with. The reads are the API's.
export interface SalaryRunPayout {
  journal_entry_id: string;
  salary_run_id: string;
  /** "L12" when the verifikat has a number, else null. */
  voucher: string | null;
  entry_date: string;
  /** The run's period, "2026-10". */
  period: string;
}
