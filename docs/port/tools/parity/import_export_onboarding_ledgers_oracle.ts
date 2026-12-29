/**
 * The ledgers Accounted's onboarding proposes for the ticked bank accounts, for the Python port (import_export.api.12).
 * record_import_export_onboarding_ledgers.py records it.
 */

import {
  allocateLedgers,
  type LedgerPickInput,
  ledgerClaims,
} from "@/lib/onboarding-books/ledger";

type CashAccounts = Parameters<typeof ledgerClaims>[0];

export function proposal(
  cashAccounts: CashAccounts,
  ticked: LedgerPickInput[],
  picks: Record<string, string>,
  chart: string[],
): unknown {
  const claims = ledgerClaims(cashAccounts, "conn-new");
  return {
    claims,
    ledgers: allocateLedgers(
      ticked,
      claims.used,
      picks,
      claims.connected,
      chart,
      claims.holders,
    ),
    withoutClaims: allocateLedgers(ticked, claims.used, picks),
  };
}
