import { PortStub } from "@/lib/port-stub";
import type { CashAccount } from "@/types";

/**
 * Stub of Accounted's src/lib/cash-accounts/primary.ts (banking.api.05) primaryIneligibleReason, which the voucher
 * series per cash account form (VoucherSeriesPerCashAccountForm, tenancy.web.01) calls per account; banking replaces
 * it with the port. Row: docs/port/manifest/stubs/tenancy.csv.
 */

export type PrimaryIneligibleReason =
  | "not_found"
  | "forbidden"
  | "disabled"
  | "not_sek"
  | "not_bank_account";

export function primaryIneligibleReason(
  _account: Pick<CashAccount, "enabled" | "currency" | "ledger_account">,
): Exclude<PrimaryIneligibleReason, "not_found" | "forbidden"> | null {
  throw new PortStub(
    "src/lib/cash-accounts/primary.ts:primaryIneligibleReason",
  );
}
