import { describe, expect, it } from "vitest";
import { getAmountToPay, hasOreToRound } from "@/lib/invoices/rounding";

// Accounted's getAmountToPay cases from src/lib/bookkeeping/__tests__/invoice-rounding.test.ts that decide the
// deduction, and its hasOreToRound cases; the whole file is services/api tests/invoicing/test_document_helper_libs.py.
const inv = (total: number, currency = "SEK") => ({ total, currency });
const co = (ore_rounding: boolean) => ({ ore_rounding });

describe("getAmountToPay", () => {
  it("applies no deduction to a credit note, linked or imported without a link", () => {
    expect(
      getAmountToPay(
        { ...inv(-1000), credited_invoice_id: "inv-0", deduction_total: 300 },
        co(true),
      ).deductionApplies,
    ).toBe(false);
    expect(
      getAmountToPay({ ...inv(-1000), deduction_total: 300 }, co(true))
        .deductionApplies,
    ).toBe(false);
  });

  it("subtracts the ROT/RUT deduction from the ROUNDED total", () => {
    const r = getAmountToPay(
      { ...inv(1234.56), deduction_total: 500 },
      co(true),
    );
    expect(r.deductionApplies).toBe(true);
    expect(r.toPay).toBe(735);
  });

  it("ignores the deduction on credit notes (fakturamodellen does not apply)", () => {
    const r = getAmountToPay(
      { ...inv(-1234.56), deduction_total: 500, credited_invoice_id: "inv-1" },
      co(true),
    );
    expect(r.deductionApplies).toBe(false);
    expect(r.toPay).toBe(-1235);
  });
});

describe("hasOreToRound", () => {
  it("a kronor total with öre, of an invoice or a credit note, and a numeric string", () => {
    expect(hasOreToRound({ currency: "SEK", total: 999.75 })).toBe(true);
    expect(hasOreToRound({ currency: null, total: -999.75 })).toBe(true);
    expect(hasOreToRound({ currency: "sek", total: "1000.40" })).toBe(true);
  });

  it("not a whole-krona total, a foreign currency or a row without its total", () => {
    expect(hasOreToRound({ currency: "SEK", total: 1000 })).toBe(false);
    expect(hasOreToRound({ currency: "SEK", total: 1000.001 })).toBe(false);
    expect(hasOreToRound({ currency: "EUR", total: 999.75 })).toBe(false);
    expect(hasOreToRound({ currency: "SEK", total: null })).toBe(false);
    expect(hasOreToRound({ currency: "SEK" })).toBe(false);
  });
});
