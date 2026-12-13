/**
 * Web copy of Accounted's src/lib/reports/vat-filing-gate.ts (reports.api.08), in part, with the TS bodies:
 * RC_BASIS_ACCOUNTS_BY_RATE and rcBasisAccountRate, which the voucher form's momskod reads
 * (lib/bookkeeping/voucher-line-vat-code.ts, bookkeeping.delta.06). The reports module owns the file.
 */
import { reverseChargeBasisAccounts } from "@/lib/vat/moms-box-mapping";

/**
 * The reverse-charge basis accounts grouped by momssats: per rate, the five
 * purchase-type families (EU goods, EU services, non-EU services, domestic
 * goods RC, domestic services RC) from VAT_ACCOUNT_TABLE. Import basis
 * (4545-4547, ruta 50) is not reverse charge and stays out. The per-rate
 * downgrade evidence reads this, and rc-basis-gaps.ts derives its flat account
 * set from it, so the scan and the evidence cannot disagree.
 */
export const RC_BASIS_ACCOUNTS_BY_RATE: Readonly<
  Record<"r25" | "r12" | "r6", readonly string[]>
> = {
  r25: reverseChargeBasisAccounts(0.25),
  r12: reverseChargeBasisAccounts(0.12),
  r6: reverseChargeBasisAccounts(0.06),
};

/** The momssats a static RC basis account books its basis at (4531 is 25 %), read from the groups above; null for any other account. */
export function rcBasisAccountRate(account: string): 0.25 | 0.12 | 0.06 | null {
  const isIn = (accounts: readonly string[]) => accounts.includes(account);
  if (isIn(RC_BASIS_ACCOUNTS_BY_RATE.r25)) return 0.25;
  if (isIn(RC_BASIS_ACCOUNTS_BY_RATE.r12)) return 0.12;
  if (isIn(RC_BASIS_ACCOUNTS_BY_RATE.r6)) return 0.06;
  return null;
}
