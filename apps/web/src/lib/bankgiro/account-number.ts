import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/bankgiro/account-number.ts (purchasing.api.03), which the web copy of
 * lib/salary/payment/bank-account.ts (checkEmployeeAccountChecksum: the employee edit form's soft check-digit
 * warning, salary.web.01) calls; purchasing replaces it with the port. Answers 'unknown', the verdict the real check
 * gives for a clearing it does not recognise, so the form stays silent instead of warning. Row:
 * docs/port/manifest/stubs/salary.csv.
 */

export type AccountChecksumResult = "valid" | "invalid" | "unknown";

export function validateSwedishAccountChecksum(
  _clearingRaw: string | null | undefined,
  _accountRaw: string | null | undefined,
): AccountChecksumResult {
  markPortStub(
    "src/lib/bankgiro/account-number.ts:validateSwedishAccountChecksum",
  );
  return "unknown";
}
