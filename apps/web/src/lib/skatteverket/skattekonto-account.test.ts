import { describe, expect, it } from "vitest";
import {
  isSkattekontoLedgerAccount,
  skattekontoAccountChoices,
  skattekontoAccountFor,
} from "./skattekonto-account";

// The browser half of Accounted's skattekonto-account.test.ts; the reads are
// tests/skatteverket/test_skattekonto_account.py in the API.
describe("the accounts a form may run its skattekonto on", () => {
  it("lets an enskild firma choose 2012, every other form only 1630", () => {
    expect(skattekontoAccountChoices("enskild_firma")).toEqual([
      "1630",
      "2012",
    ]);
    expect(skattekontoAccountChoices("aktiebolag")).toEqual(["1630"]);
    expect(skattekontoAccountChoices("ekonomisk_forening")).toEqual(["1630"]);
    expect(skattekontoAccountChoices("ideell_forening")).toEqual(["1630"]);
  });

  it("honours a stored 2012 only for an enskild firma (the TS mirror of company_skattekonto_account)", () => {
    expect(skattekontoAccountFor("enskild_firma", "2012")).toBe("2012");
    expect(skattekontoAccountFor("enskild_firma", null)).toBe("1630");
    expect(skattekontoAccountFor("enskild_firma", "1930")).toBe("1630");
    expect(skattekontoAccountFor("aktiebolag", "2012")).toBe("1630");
    expect(isSkattekontoLedgerAccount("2012")).toBe(true);
    expect(isSkattekontoLedgerAccount(2012)).toBe(false);
  });
});
