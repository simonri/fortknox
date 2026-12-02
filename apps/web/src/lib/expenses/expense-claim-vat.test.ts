import { describe, expect, it } from "vitest";
import {
  EXPENSE_VAT_CASES,
  expenseClaimReverseChargeLines,
  expenseVatCasesForReceipt,
  reverseChargeForVatCase,
  vatCaseFromReceipt,
} from "@/lib/expenses/expense-claim-vat";
import { RENDERED_PORT_STUBS } from "@/lib/port-stub";

/**
 * Pins the stub's copied functions to Accounted's src/lib/expenses/__tests__/expense-claim-vat.test.ts at the pin
 * (RULINGS ruling 1): every vatCaseFromReceipt, expenseVatCasesForReceipt and reverseChargeForVatCase case. The
 * expenseClaimReverseChargeLines cases wait for purchasing's port; until then the stub answers null.
 */
describe("vatCaseFromReceipt (crm#1028: never guess the moms)", () => {
  const answer = (
    currency: string,
    vatAmount: number | null | undefined,
    sellerVatNumber?: string | null,
  ) => vatCaseFromReceipt({ currency, vatAmount, sellerVatNumber });

  it("answers only from VAT the receipt shows: SEK moms is Swedish, VAT in another currency is foreign", () => {
    expect(answer("SEK", 125)).toBe("domestic");
    expect(answer("sek", 25, "SE556677889901")).toBe("domestic");
    expect(answer("EUR", 20)).toBe("abroad");
    expect(answer("EUR", 20, "DE123456789")).toBe("abroad");
    expect(answer("USD", 4.5, "EU372000041")).toBe("abroad");
  });

  it("leaves the answer to the user when the receipt shows no VAT, whatever the currency", () => {
    expect(answer("USD", 0)).toBeNull();
    expect(answer("EUR", 0, "IE6388047V")).toBeNull();
    expect(answer("SEK", 0)).toBeNull();
  });

  it("leaves the answer to the user when the VAT was not read", () => {
    expect(answer("EUR", null)).toBeNull();
    expect(answer("SEK", undefined)).toBeNull();
  });

  it("does not call SEK moms Swedish when the seller VAT number is from another country", () => {
    expect(answer("SEK", 250, "IE6388047V")).toBeNull();
    expect(answer("SEK", 250, "ie 638 8047 v")).toBeNull();
    expect(answer("SEK", 250, "12-3456789")).toBe("domestic");
  });

  it("does not call VAT in another currency foreign when the VAT number is Swedish (crm#1028 review)", () => {
    expect(answer("EUR", 25, "SE556677889901")).toBeNull();
    expect(answer("usd", 25, "se 5566778899 01")).toBeNull();
    expect(answer("EUR", 25, "12-3456789")).toBe("abroad");
  });

  it("does not call SEK moms Swedish when the Swedish VAT number sits beside an address abroad", () => {
    expect(
      vatCaseFromReceipt({
        currency: "SEK",
        vatAmount: 30,
        sellerVatNumber: "SE502012345601",
        sellerAddress: "1 Example Road\nSingapore 123456",
      }),
    ).toBeNull();
    expect(
      vatCaseFromReceipt({
        currency: "SEK",
        vatAmount: 30,
        sellerVatNumber: "SE556677889901",
        sellerAddress: "Storgatan 1, 111 22 Stockholm",
      }),
    ).toBe("domestic");
  });
});

describe("expenseVatCasesForReceipt: what the dialog offers (crm#1028 review)", () => {
  it("offers every answer, the gross one before reverse charge, when the category says nothing", () => {
    expect(expenseVatCasesForReceipt({ merchantCategory: null })).toEqual([
      "domestic",
      "abroad",
      "reverse_charge_eu",
      "reverse_charge_non_eu",
    ]);
    expect(expenseVatCasesForReceipt({ merchantCategory: "other" })).toEqual(
      EXPENSE_VAT_CASES,
    );
    expect(expenseVatCasesForReceipt({})).toEqual(EXPENSE_VAT_CASES);
  });

  it.each([
    "restaurant",
    "cafe",
    "taxi",
    "parking",
    "fuel",
    "grocery",
    "hotel",
  ])(
    "offers no reverse charge for a %s receipt, taxed where it is bought",
    (merchantCategory) => {
      expect(expenseVatCasesForReceipt({ merchantCategory })).toEqual([
        "domestic",
        "abroad",
      ]);
    },
  );

  it("asks for a foreign taxi receipt without VAT and offers the gross answer instead of reverse charge", () => {
    expect(vatCaseFromReceipt({ currency: "USD", vatAmount: 0 })).toBeNull();
    const offered = expenseVatCasesForReceipt({ merchantCategory: "taxi" });
    expect(offered).toContain("abroad");
    expect(offered.map(reverseChargeForVatCase).filter(Boolean)).toEqual([]);
  });
});

describe("reverseChargeForVatCase", () => {
  it("maps the two reverse-charge answers to their kind and nothing else", () => {
    expect(
      EXPENSE_VAT_CASES.map((c) => [c, reverseChargeForVatCase(c)]),
    ).toEqual([
      ["domestic", undefined],
      ["abroad", undefined],
      ["reverse_charge_eu", "eu_services"],
      ["reverse_charge_non_eu", "non_eu_services"],
    ]);
  });
});

describe("expenseClaimReverseChargeLines (stub)", () => {
  it("answers null without throwing, so the dialog blocks Bokför instead of crashing", () => {
    expect(
      expenseClaimReverseChargeLines(1000, "eu_services", "6540", null),
    ).toBeNull();
    expect(RENDERED_PORT_STUBS).toContain(
      "src/lib/expenses/expense-claim-vat.ts:expenseClaimReverseChargeLines",
    );
  });
});
