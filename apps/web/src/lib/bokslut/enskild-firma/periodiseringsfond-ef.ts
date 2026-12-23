// Types-only stub of Accounted's src/lib/bokslut/enskild-firma/periodiseringsfond-ef.ts (closing.api.05): the fund
// shapes the ef-declaration preview answers, for EfDeclarationSection (bookkeeping.delta.08). The classification stays
// on the server. Row: docs/port/manifest/stubs/bookkeeping.csv.

export interface EfExistingFond {
  /** Vilket år fonden avsattes. */
  cohort_year: number;
  /** Aktuellt saldo (positivt). */
  balance: number;
}

/**
 * Where a fund stands in the closing year: `mandatory` reaches its last year
 * now, `overdue` passed it in an earlier year, `optional` may still stay, and
 * `invalid` is not an earlier year's fund at all (this year's avsättning is
 * computed separately).
 */
export type EfFondStatus = "mandatory" | "overdue" | "optional" | "invalid";

export interface EfFondState extends EfExistingFond {
  latest_return_year: number;
  status: EfFondStatus;
}
