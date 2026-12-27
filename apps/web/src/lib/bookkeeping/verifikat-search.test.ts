import { describe, expect, it } from "vitest";
import {
  isBoundedVerifikatScope,
  readVerifikatSearch,
} from "./verifikat-search";

const NOTHING = { voucher: null, account: null, amount: null, dates: null };

describe("readVerifikatSearch", () => {
  it("reads plain text as nothing but text", () => {
    expect(readVerifikatSearch("hyra kvartal 1")).toEqual(NOTHING);
    expect(readVerifikatSearch("konto 1630")).toEqual(NOTHING);
    expect(readVerifikatSearch("1630a")).toEqual(NOTHING);
  });

  it("reads a voucher label in the forms people type", () => {
    for (const needle of ["A71", "a71", "a 71", "A-71", "  A71 "]) {
      expect(readVerifikatSearch(needle), needle).toEqual({
        ...NOTHING,
        voucher: { series: "A", number: 71 },
      });
    }
  });

  it("reads an amount in every form the box promises, to the öre", () => {
    expect(readVerifikatSearch("12 500").amount).toBe(12500);
    expect(readVerifikatSearch("12500").amount).toBe(12500);
    expect(readVerifikatSearch("12 500,50").amount).toBe(12500.5);
    expect(readVerifikatSearch("12500.5").amount).toBe(12500.5);
    expect(readVerifikatSearch("12 500 kr").amount).toBe(12500);
    // The non-breaking space sv-SE formatting writes between thousands.
    expect(readVerifikatSearch("12 500,00 kr").amount).toBe(12500);
  });

  it("searches a magnitude: the sign of a pasted amount is dropped", () => {
    expect(readVerifikatSearch("-12500").amount).toBe(12500);
  });

  it("does not read zero as an amount: every line has one side at zero", () => {
    for (const needle of ["0", "00", "0,00", "0 kr"]) {
      expect(readVerifikatSearch(needle).amount, needle).toBeNull();
    }
  });

  it("does not read a number too long to be an amount", () => {
    expect(readVerifikatSearch("99999999999999999999999").amount).toBeNull();
  });

  it("reads four digits as an account number and as an amount", () => {
    expect(readVerifikatSearch("1930")).toEqual({
      ...NOTHING,
      account: "1930",
      amount: 1930,
    });
    // Three or five digits are an amount only.
    expect(readVerifikatSearch("193")).toEqual({ ...NOTHING, amount: 193 });
    expect(readVerifikatSearch("19300")).toEqual({ ...NOTHING, amount: 19300 });
  });

  it("reads one day", () => {
    expect(readVerifikatSearch("2026-03-15")).toEqual({
      ...NOTHING,
      dates: { from: "2026-03-15", to: "2026-03-15" },
    });
  });

  it("reads a month as its first to its last day", () => {
    expect(readVerifikatSearch("2026-03").dates).toEqual({
      from: "2026-03-01",
      to: "2026-03-31",
    });
    expect(readVerifikatSearch("2026-02").dates).toEqual({
      from: "2026-02-01",
      to: "2026-02-28",
    });
    expect(readVerifikatSearch("2028-02").dates).toEqual({
      from: "2028-02-01",
      to: "2028-02-29",
    });
    expect(readVerifikatSearch("2026-12").dates).toEqual({
      from: "2026-12-01",
      to: "2026-12-31",
    });
  });

  it("does not read a day or a month that does not exist", () => {
    for (const needle of [
      "2026-02-31",
      "2026-13-01",
      "2026-13",
      "2026-00",
      "0202-03-15",
    ]) {
      expect(readVerifikatSearch(needle).dates, needle).toBeNull();
    }
  });

  it("does not read a bare year as a date: it is an account number and an amount", () => {
    expect(readVerifikatSearch("2026")).toEqual({
      ...NOTHING,
      account: "2026",
      amount: 2026,
    });
  });

  it("does not read other date spellings, which are amounts or text", () => {
    expect(readVerifikatSearch("20260315")).toEqual({
      ...NOTHING,
      amount: 20260315,
    });
    expect(readVerifikatSearch("15/3 2026")).toEqual(NOTHING);
    expect(readVerifikatSearch("2026-3-15")).toEqual(NOTHING);
  });
});

describe("isBoundedVerifikatScope", () => {
  it("is bounded by a fiscal period, and by nothing else", () => {
    expect(isBoundedVerifikatScope({ periodId: "period-1" })).toBe(true);
    for (const periodId of [null, undefined, ""]) {
      expect(isBoundedVerifikatScope({ periodId }), String(periodId)).toBe(
        false,
      );
    }
  });
});
