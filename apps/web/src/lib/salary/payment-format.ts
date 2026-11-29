/**
 * The salary payment file formats and the URLs of their bank list.
 *
 * Kept free of server imports so client components can narrow a format that
 * arrives as DOM text (a select value) to the known union before it reaches
 * a URL, and build that URL with encoded parameters only.
 *
 * Port of src/lib/salary/payment/payment-format.ts. The server's copy of the
 * format list is api.salary.payment.build_payment_file. The URL is the
 * Fortknox route path (Accounted's without `/api`); a download prefixes it
 * with apiUrl().
 */

export const SALARY_PAYMENT_FILE_FORMATS = ["pain001", "bg_lb"] as const;
export type SalaryPaymentFileFormat =
  (typeof SALARY_PAYMENT_FILE_FORMATS)[number];

/** The format when `value` is one of the known formats, otherwise null. */
export function parseSalaryPaymentFormat(
  value: unknown,
): SalaryPaymentFileFormat | null {
  return (SALARY_PAYMENT_FILE_FORMATS as readonly unknown[]).includes(value)
    ? (value as SalaryPaymentFileFormat)
    : null;
}

/**
 * Path of the bank list (JSON) or its PDF for a run and format. The run id is
 * path-encoded and the format, re-checked against the allow-list, goes into
 * the query through URLSearchParams.
 */
export function salaryBankListUrl(
  salaryRunId: string,
  format: SalaryPaymentFileFormat,
  kind: "json" | "pdf" = "json",
): string {
  const checked = parseSalaryPaymentFormat(format);
  if (!checked) throw new Error("Unknown salary payment file format");
  const path = `/salary/runs/${encodeURIComponent(salaryRunId)}/payment/bank-list${kind === "pdf" ? "/pdf" : ""}`;
  return `${path}?${new URLSearchParams({ format: checked }).toString()}`;
}
