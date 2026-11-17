import type { CashAccount } from "@/types";

/**
 * Owner-type stub (RULINGS 1) of Accounted's src/lib/cash-accounts/labels.ts (banking.api.05): only the
 * CashAccountWithBank shape, which the reference-data list (lib/reference-data), its seed and the settings
 * cash-account forms read. Banking ports the label helpers (cashAccountBankName, cashAccountKontoLabel,
 * cashAccountLogoUrl) here.
 *
 * A cash_accounts row with its connection's bank name and status embedded:
 * `select('*, bank_connection:bank_connections(bank_name, status)')`. The
 * status tells a live claim from one left on a revoked connection.
 */
export type CashAccountWithBank = CashAccount & {
  bank_connection: { bank_name: string | null; status?: string | null } | null;
};
