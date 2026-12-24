import { describe, expect, it } from "vitest";
import {
  formatAmountInput,
  multiplyOre,
  parseAmountInput,
  parseAmountTerm,
  parseDecimalInput,
  roundOre,
} from "@/lib/money";

/**
 * The web copy of money.ts against Accounted's src/lib/__tests__/money.test.ts at the pin: every multiplyOre,
 * parseAmountInput, parseDecimalInput, parseAmountTerm and formatAmountInput case (the API's twin is api.money's own test). The
 * call-site scan of parseAmountInput reads Accounted's source tree and is not repeated here.
 */
describe("multiplyOre", () => {
  it("rounds the decimal product, not the float one, half away from zero: what round(a * b, 2) answers in PostgreSQL", () => {
    expect(roundOre(33.33 * 11.5)).toBe(383.29);
    expect(multiplyOre(33.33, 11.5)).toBe(383.3);
    expect(multiplyOre(79999.99, 11.5)).toBe(919999.89);
    expect(multiplyOre(80000.01, 10.25)).toBe(820000.1);
    expect(multiplyOre(1.005, 10.25)).toBe(10.3);
    expect(multiplyOre(1.005, 1)).toBe(1.01);
    expect(multiplyOre(100, 11.4532871)).toBe(1145.33);
  });

  it("keeps exact products, signs, zero and large or exponent-written numbers", () => {
    expect(multiplyOre(500, 11.5)).toBe(5750);
    expect(multiplyOre(-33.33, 11.5)).toBe(-383.3);
    expect(multiplyOre(33.33, -11.5)).toBe(-383.3);
    expect(multiplyOre(0, 11.5)).toBe(0);
    expect(multiplyOre(1e21, 2)).toBe(2e21);
    expect(multiplyOre(1e-7, 1)).toBe(0);
    expect(multiplyOre(123456789.12, 9.87654321)).toBe(1219326312.31);
    expect(Number.isNaN(multiplyOre(Number.NaN, 1))).toBe(true);
  });
});

describe("parseAmountInput", () => {
  it("reads the Swedish form a person types or pastes: space groups, decimal comma", () => {
    expect(parseAmountInput("12 345,67")).toBe(12345.67);
    expect(parseAmountInput("1 234 567,89")).toBe(1234567.89);
    expect(parseAmountInput("12345,67")).toBe(12345.67);
  });

  it("accepts non-breaking and narrow no-break spaces as group separators", () => {
    expect(parseAmountInput("12 345,67")).toBe(12345.67);
    expect(parseAmountInput("12 345,67")).toBe(12345.67);
    expect(parseAmountInput("1 000")).toBe(1000);
  });

  it("accepts a dot as decimal separator", () => {
    expect(parseAmountInput("12345.67")).toBe(12345.67);
    expect(parseAmountInput("12 345.67")).toBe(12345.67);
  });

  it("reads dot or comma thousands when the other mark is the decimal", () => {
    expect(parseAmountInput("1.234,56")).toBe(1234.56);
    expect(parseAmountInput("1,234.56")).toBe(1234.56);
    expect(parseAmountInput("1.234.567,89")).toBe(1234567.89);
    expect(parseAmountInput("1,234,567.89")).toBe(1234567.89);
  });

  it("accepts an ASCII hyphen or a Unicode minus sign", () => {
    expect(parseAmountInput("-500")).toBe(-500);
    expect(parseAmountInput("−500")).toBe(-500);
    expect(parseAmountInput("−12 345,67")).toBe(-12345.67);
  });

  it("trims surrounding whitespace and tolerates a half-typed decimal", () => {
    expect(parseAmountInput("  100  ")).toBe(100);
    expect(parseAmountInput("12,")).toBe(12);
    expect(parseAmountInput(",5")).toBe(0.5);
  });

  it("rounds to the öre with roundOre", () => {
    expect(parseAmountInput("1,005")).toBe(roundOre(1.005));
    expect(parseAmountInput("10,075")).toBe(10.08);
    expect(parseAmountInput("0,001")).toBe(0);
  });

  it("never returns negative zero", () => {
    expect(Object.is(parseAmountInput("-0"), 0)).toBe(true);
    expect(Object.is(parseAmountInput("-0,001"), 0)).toBe(true);
  });

  it("returns null for empty or non-amount input instead of guessing", () => {
    for (const input of [
      "",
      "   ",
      "-",
      ",",
      "abc",
      "12 kr",
      "1e5",
      "Infinity",
      "0x10",
      "12,3,4",
      "1.234.567",
      "1,23.45",
      "12-3",
      "--5",
      null,
      undefined,
    ]) {
      expect(
        parseAmountInput(input as string | null | undefined),
        String(input),
      ).toBeNull();
    }
  });
});

describe("parseDecimalInput", () => {
  it("reads the same Swedish forms as parseAmountInput, without rounding", () => {
    expect(parseDecimalInput("12 345,6789")).toBe(12345.6789);
    expect(parseDecimalInput("0,125")).toBe(0.125);
    expect(parseDecimalInput("10,8642")).toBe(10.8642);
    expect(parseDecimalInput("−1,5")).toBe(-1.5);
  });

  it("refuses the same ambiguous or non-numeric input", () => {
    for (const input of [
      "",
      "-",
      ",",
      "abc",
      "1e5",
      "12,3,4",
      "1.234.567",
      null,
      undefined,
    ]) {
      expect(
        parseDecimalInput(input as string | null | undefined),
        String(input),
      ).toBeNull();
    }
  });

  it("never returns negative zero", () => {
    expect(Object.is(parseDecimalInput("-0"), 0)).toBe(true);
  });
});

describe("parseAmountTerm", () => {
  it("parses plain, spaced, and decimal amounts", () => {
    expect(parseAmountTerm("14000")).toBe(14000);
    expect(parseAmountTerm("14 000")).toBe(14000);
    expect(parseAmountTerm("17\u00a0500")).toBe(17500);
    expect(parseAmountTerm("17 500,50")).toBe(17500.5);
    expect(parseAmountTerm("17500.50")).toBe(17500.5);
  });

  it('reads an amount with a trailing "kr", as a list or a total writes it', () => {
    expect(parseAmountTerm("12 500 kr")).toBe(12500);
    expect(parseAmountTerm("12500kr")).toBe(12500);
    expect(parseAmountTerm("12 500,50 Kr")).toBe(12500.5);
  });

  it("rejects non-amounts", () => {
    expect(parseAmountTerm("Testbrand")).toBeNull();
    expect(parseAmountTerm("26-27")).toBeNull();
    expect(parseAmountTerm("14000,123")).toBeNull();
    expect(parseAmountTerm("")).toBeNull();
    expect(parseAmountTerm("kr")).toBeNull();
    expect(parseAmountTerm("12 500 kronor")).toBeNull();
  });
});

describe("formatAmountInput", () => {
  it("writes two decimals with a decimal comma and no grouping", () => {
    expect(formatAmountInput(1234.5)).toBe("1234,50");
    expect(formatAmountInput(1234567.891)).toBe("1234567,89");
    expect(formatAmountInput(-12.3)).toBe("-12,30");
    expect(formatAmountInput(0)).toBe("0,00");
  });

  it("writes a dot for number inputs", () => {
    expect(formatAmountInput(1234.5, ".")).toBe("1234.50");
  });

  it("rounds half away from zero where a float formatter rounds it down", () => {
    expect(formatAmountInput(1.005, ".")).toBe("1.01");
    expect(formatAmountInput(10.075)).toBe("10,08");
  });

  it("never writes a negative zero", () => {
    expect(formatAmountInput(-0)).toBe("0,00");
    expect(formatAmountInput(-0.001)).toBe("0,00");
  });

  it("round-trips through parseAmountInput", () => {
    for (const n of [0, 1, 0.5, 1.01, 12345.67, -9876.54, 1234567.89]) {
      expect(parseAmountInput(formatAmountInput(n))).toBe(n);
      expect(parseAmountInput(formatAmountInput(n, "."))).toBe(n);
    }
  });
});
