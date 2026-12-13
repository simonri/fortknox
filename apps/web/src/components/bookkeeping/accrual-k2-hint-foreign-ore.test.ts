import { describe, expect, it } from "vitest";
import { resolveAccrualAmountSek } from "@/components/bookkeeping/accrual-k2-hint";

/**
 * The accrual-hint case of src/lib/bookkeeping/__tests__/foreign-amount-to-ore.test.ts
 * (its other doors are services/api/src/api/tests/bookkeeping/test_foreign_amount_to_ore.py):
 * a foreign amount times a rate rounds on the written decimals, as Postgres numeric
 * rounds it. `sek` is what SELECT round(a * b, 2) answers.
 */
const PAIRS: ReadonlyArray<[amount: number, rate: number, sek: number]> = [
  [1630, 11.1465, 18168.8],
  [1410, 11.1465, 15716.57],
  [850, 10.9155, 9278.18],
  [835, 11.055, 9230.93],
  [50, 10.9635, 548.18],
  [150, 11.7285, 1759.28],
  [30, 10.9455, 328.37],
  [595, 10.973, 6528.94],
  [1450, 11.0565, 16031.93],
  [3419, 10.885, 37215.82],
  [4450, 11.7829, 52433.91],
  [56650, 11.1465, 631449.23],
  [33.33, 11.5, 383.3],
];

describe("a foreign amount in öre", () => {
  it.each(PAIRS)("%d x %d on the accrual hint", (amount, rate, sek) => {
    expect(
      resolveAccrualAmountSek({ amount, currency: "EUR", exchangeRate: rate }),
    ).toBe(sek);
  });
});
