/**
 * Owner-value stub (RULINGS ruling 1) of Accounted's src/lib/cash-accounts/ledger-slots.ts (banking.api.05): the
 * suggested BAS account per currency, which bookkeeping.api.05's fx-line-slot tie-break reads before banking lands.
 * Pinned to the TS values by ledger-slots.test.ts; banking replaces the file with the port and keeps the value. Row:
 * docs/port/manifest/stubs/bookkeeping.csv.
 */

/** Suggested BAS account per currency. */
export const CURRENCY_LEDGER_DEFAULTS: Record<string, string> = {
  SEK: "1930",
  EUR: "1932",
  USD: "1933",
  GBP: "1934",
};
