// Port of Accounted's src/lib/bookkeeping/__tests__/bas-account-numbers.test.ts at f55bc8614, with the
// ACCOUNT_CLASS_LABELS case of bas-reference.test.ts (its other cases: services/api .../tests/ledger/test_bas_reference.py).
import { describe, expect, it } from "vitest";
import {
  BAS_ACCOUNT_NUMBERS,
  isStandardBASAccountNumber,
} from "./bas-account-numbers";
import { BAS_REFERENCE } from "./bas-data";
import { ACCOUNT_CLASS_LABELS } from "./bas-labels";
import { isStandardBASAccount } from "./bas-reference";

describe("bas-account-numbers (generated)", () => {
  it("matches the BAS chart exactly, so the light module never drifts from the data", () => {
    const fromChart = [
      ...new Set(BAS_REFERENCE.map((a) => a.account_number)),
    ].sort();
    expect([...BAS_ACCOUNT_NUMBERS]).toEqual(fromChart);
  });

  it("answers isStandardBASAccount identically", () => {
    for (const n of ["1930", "2440", "3001", "6110", "9999", "0000", "19300"]) {
      expect(isStandardBASAccountNumber(n)).toBe(isStandardBASAccount(n));
    }
  });
});

describe("ACCOUNT_CLASS_LABELS", () => {
  it("has labels for all 8 classes", () => {
    for (let i = 1; i <= 8; i++) {
      expect(ACCOUNT_CLASS_LABELS[i]).toBeDefined();
    }
  });
});
