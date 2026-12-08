import { multiplyOre } from "@/lib/money-input";

/**
 * Stub of sekOfForeign and isLedgerCurrency from Accounted's src/lib/bookkeeping/currency-utils.ts (ledger.api.08,
 * whose port is apps/web/src/lib/bookkeeping/currency-utils.ts at the previous pin), with their TS bodies. ledger
 * brings currency-utils.ts to the pin, exports them from it and deletes this file.
 */

/**
 * A foreign amount in kronor, in whole öre: the one rounding of amount x rate.
 *
 * On the decimals the two numbers are written with, half away from zero, as
 * PostgreSQL's round(amount * rate, 2) answers on numeric: the double product
 * lands on the wrong side of a half öre (30 x 10.9455 is 328.36499... as a
 * double, 328.365 in decimals: 328.37), and whole euros at a rate ending in 5
 * are exact half öre on 8 % of foreign invoices. A preview in floats showed
 * another 1510 than the RPC posted.
 *
 * The sign stays outside the magnitude, so minus an amount converts to minus
 * its SEK and a credit note cancels its invoice to the öre. roundOre takes a
 * negative exact half toward zero, a pinned decision about kronor: at a foreign
 * rate it put a credit note one öre beside the invoice it cancels.
 *
 * The rate is the caller's and must be positive: resolveSekAmountOrNull is the
 * ladder for a row that may have none.
 */
export function sekOfForeign(amount: number, rate: number): number {
  return multiplyOre(amount, rate);
}

/**
 * Whether `currency` is the ledger currency (kronor today; unset means
 * kronor). Code that only needs "is this invoice foreign?" asks here, so
 * the answer follows the jurisdiction setting instead of a 'SEK' literal at
 * each call site.
 */
export function isLedgerCurrency(currency: string | null | undefined): boolean {
  return !currency || currency === "SEK";
}
