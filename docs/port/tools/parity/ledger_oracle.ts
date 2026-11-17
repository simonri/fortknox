/**
 * Ledger data exports for the Python port (ledger.api.01): the BAS 2026 catalogue split by its per-class bas-data
 * files, and the generated BAS_ACCOUNT_NUMBERS list. record_ledger.py writes api/accounts/bas_data/*.py from these and
 * records the parity fixtures.
 */
import { BAS_ACCOUNT_NUMBERS } from "@/lib/bookkeeping/bas-account-numbers";
import { CLASS_1_ACCOUNTS } from "@/lib/bookkeeping/bas-data/class-1-assets";
import { CLASS_2_ACCOUNTS } from "@/lib/bookkeeping/bas-data/class-2-equity-liabilities";
import { CLASS_3_ACCOUNTS } from "@/lib/bookkeeping/bas-data/class-3-revenue";
import { CLASS_4_ACCOUNTS } from "@/lib/bookkeeping/bas-data/class-4-purchases";
import { CLASS_5_ACCOUNTS } from "@/lib/bookkeeping/bas-data/class-5-external-expenses";
import { CLASS_6_ACCOUNTS } from "@/lib/bookkeeping/bas-data/class-6-other-external";
import { CLASS_7_ACCOUNTS } from "@/lib/bookkeeping/bas-data/class-7-personnel";
import { CLASS_8_ACCOUNTS } from "@/lib/bookkeeping/bas-data/class-8-financial";

export function basClasses(): Record<string, unknown[]> {
  return {
    class_1_assets: CLASS_1_ACCOUNTS,
    class_2_equity_liabilities: CLASS_2_ACCOUNTS,
    class_3_revenue: CLASS_3_ACCOUNTS,
    class_4_purchases: CLASS_4_ACCOUNTS,
    class_5_external_expenses: CLASS_5_ACCOUNTS,
    class_6_other_external: CLASS_6_ACCOUNTS,
    class_7_personnel: CLASS_7_ACCOUNTS,
    class_8_financial: CLASS_8_ACCOUNTS,
  };
}

export function basAccountNumbers(): readonly string[] {
  return BAS_ACCOUNT_NUMBERS;
}
