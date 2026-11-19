import { describe, expect, it, vi } from "vitest";
import { PortStub } from "@/lib/port-stub";
import {
  matchesVoucherSearch,
  type SearchableVoucherLine,
} from "@/lib/reconciliation/voucher-search";

// parseAmountTerm is invoicing's (invoice-search.ts, a PortStub here until invoicing.api.06 lands). Its TS body stands
// in only while the real module still throws, so these cases run the real port once it exists.
vi.mock("@/lib/invoices/invoice-search", async (importOriginal) => {
  const real =
    await importOriginal<typeof import("@/lib/invoices/invoice-search")>();
  try {
    real.parseAmountTerm("1");
    return real;
  } catch (err) {
    if (!(err instanceof PortStub)) throw err;
    return {
      ...real,
      parseAmountTerm: (term: string): number | null => {
        const compact = term.replace(/\s/g, "").replace(",", ".");
        if (!/^-?\d+(\.\d{1,2})?$/.test(compact)) return null;
        const value = Number(compact);
        return Number.isFinite(value) ? Math.abs(value) : null;
      },
    };
  }
});

function line(
  overrides: Partial<SearchableVoucherLine> = {},
): SearchableVoucherLine {
  return {
    debit_amount: 25000,
    credit_amount: 0,
    entry_date: "2026-07-30",
    entry_description: "Rättelse: insättning",
    line_description: null,
    voucher: "A6",
    ...overrides,
  };
}

describe("matchesVoucherSearch", () => {
  it("matches everything on an empty term", () => {
    expect(matchesVoucherSearch(line(), "   ")).toBe(true);
  });

  it('does not let "25000" hit a 250 000 kr verifikat (no digit substring match)', () => {
    expect(
      matchesVoucherSearch(
        line({ debit_amount: 250000, voucher: "A2" }),
        "25000",
      ),
    ).toBe(false);
    expect(matchesVoucherSearch(line(), "25000")).toBe(true);
  });

  it("accepts Swedish amount formats", () => {
    // The second term's separator is a NBSP, as sv-SE formatting prints it.
    for (const term of [
      "25 000",
      "25 000",
      "25000,00",
      "25000.00",
      "25 000,00",
      "-25000",
    ]) {
      expect(matchesVoucherSearch(line(), term)).toBe(true);
    }
  });

  it("matches a credit line by magnitude, to the öre", () => {
    const credit = line({ debit_amount: 0, credit_amount: 1672.99 });
    expect(matchesVoucherSearch(credit, "-1672,99")).toBe(true);
    expect(matchesVoucherSearch(credit, "1672,99")).toBe(true);
    expect(matchesVoucherSearch(credit, "1672,9")).toBe(false);
    expect(matchesVoucherSearch(credit, "1672")).toBe(false);
  });

  it("keeps voucher number, date and description as text search", () => {
    expect(matchesVoucherSearch(line(), "a6")).toBe(true);
    expect(matchesVoucherSearch(line(), "2026-07")).toBe(true);
    expect(matchesVoucherSearch(line(), "rättelse")).toBe(true);
    expect(
      matchesVoucherSearch(line({ line_description: "OCR 4455" }), "4455"),
    ).toBe(true);
    expect(matchesVoucherSearch(line(), "A7")).toBe(false);
  });
});
