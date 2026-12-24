import { describe, expect, it } from "vitest";
import { getAmountToPay } from "@/lib/invoices/rounding";

// Accounted's getAmountToPay cases from src/lib/bookkeeping/__tests__/invoice-rounding.test.ts that decide the
// deduction; the whole file is services/api tests/invoicing/test_document_helper_libs.py.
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
