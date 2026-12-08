import { describe, expect, it } from "vitest";
import { isCardLedgerAccount } from "@/lib/cash-accounts/card-ledger";

/**
 * Pins the stub to Accounted's src/lib/cash-accounts/__tests__/card-ledger.test.ts at the pin (RULINGS ruling 1):
 * every isCardLedgerAccount case. The isCardCashAccount, cardLedgersOf and suggestCardLedger cases stay with
 * banking's port of the file.
 */
describe("isCardLedgerAccount", () => {
  it.each(["2480", "2485", "2489", "2890", "2894", "2896", "2899"])(
    "accepts %s",
    (account) => {
      expect(isCardLedgerAccount(account)).toBe(true);
    },
  );

  it.each([
    "2893",
    "2891",
    "2892",
    "2895",
    "2897",
    "2898",
    "2440",
    "1930",
    "2490",
    "28900",
    "",
    null,
    undefined,
  ])("refuses %s", (account) => {
    expect(isCardLedgerAccount(account as string)).toBe(false);
  });
});
