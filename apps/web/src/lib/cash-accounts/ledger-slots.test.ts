import { describe, expect, it } from "vitest";
import { CURRENCY_LEDGER_DEFAULTS } from "@/lib/cash-accounts/ledger-slots";

/**
 * Pins the owner-value stub CURRENCY_LEDGER_DEFAULTS to the value Accounted's src/lib/cash-accounts/ledger-slots.ts
 * spells (RULINGS ruling 1). Banking replaces the stub file with the port and keeps the value.
 */
describe("owner-value stub: ledger-slots", () => {
  it("CURRENCY_LEDGER_DEFAULTS is the suggested 19xx account per currency", () => {
    expect(CURRENCY_LEDGER_DEFAULTS).toEqual({
      SEK: "1930",
      EUR: "1932",
      USD: "1933",
      GBP: "1934",
    });
  });
});
