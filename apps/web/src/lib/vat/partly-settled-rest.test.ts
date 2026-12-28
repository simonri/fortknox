// The rule of src/lib/vat/partly-settled-rest.ts on its own. Accounted runs it on built proposals in
// src/lib/reports/__tests__/vat-settlement-match.test.ts, ported to
// services/api/src/api/tests/reports/test_vat_settlement_match.py; its cases on fixed lines are here.
import { describe, expect, it } from "vitest";
import {
  VAT_ACCOUNTS,
  VAT_SETTLEMENT_NET_ACCOUNTS,
} from "@/lib/reports/vat-declaration";
import { partlySettledRestBooksAlone } from "./partly-settled-rest";

const proposal = (
  accounts: string[],
  entry_date_reason: string | null = null,
) => ({
  lines: accounts.map((account_number) => ({ account_number })),
  entry_date_reason,
});

describe("partlySettledRestBooksAlone", () => {
  it("books a rest with a declaration line and a 2650 or 1650 line, dated inside the period", () => {
    expect(partlySettledRestBooksAlone(proposal(["2611", "2650"]))).toBe(true);
    expect(
      partlySettledRestBooksAlone(proposal(["2641", "1650", "3740"])),
    ).toBe(true);
  });

  it("does not book a rest dated after the period", () => {
    expect(
      partlySettledRestBooksAlone(proposal(["2611", "2650"], "period_locked")),
    ).toBe(false);
  });

  it("does not book VAT that nets to zero, which has no 2650 or 1650 line", () => {
    expect(partlySettledRestBooksAlone(proposal(["2614", "2645"]))).toBe(false);
  });

  it("does not book a rest only on the company's own 26xx accounts", () => {
    expect(partlySettledRestBooksAlone(proposal(["2617", "2650"]))).toBe(false);
  });

  it("books a rest on the company's own account beside a fixed declaration account", () => {
    expect(
      partlySettledRestBooksAlone(proposal(["2611", "2617", "2650"])),
    ).toBe(true);
  });

  it("reads a rest by its accounts alone, whatever side its lines are on", () => {
    const sameSide = {
      lines: [
        { account_number: "2611", debit_amount: 0.4, credit_amount: 0 },
        { account_number: "2650", debit_amount: 1, credit_amount: 0 },
        { account_number: "3740", debit_amount: 0, credit_amount: 1.4 },
      ],
      entry_date_reason: null,
    };
    expect(partlySettledRestBooksAlone(sameSide)).toBe(true);
  });
});

describe("the account lists", () => {
  it("hold the declaration's accounts, without the label-only and vilande ones", () => {
    expect(VAT_ACCOUNTS).toHaveLength(68);
    expect(VAT_ACCOUNTS).not.toContain("3521");
    expect(VAT_ACCOUNTS).not.toContain("2618");
    expect(VAT_SETTLEMENT_NET_ACCOUNTS).toEqual(["2650", "1650"]);
  });
});
