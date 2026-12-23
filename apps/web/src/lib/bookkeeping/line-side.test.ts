import { describe, expect, it } from "vitest";
import { creditNatural, debitNatural } from "./line-side";

describe("line-side: signed amount to one-sided line amounts", () => {
  it("debitNatural books a positive amount as debit", () => {
    expect(debitNatural(16000)).toEqual({
      debit_amount: 16000,
      credit_amount: 0,
    });
  });

  it("debitNatural flips a negative amount to the credit side (öresavrundning on 3740)", () => {
    expect(debitNatural(-0.25)).toEqual({
      debit_amount: 0,
      credit_amount: 0.25,
    });
  });

  it("creditNatural books a positive amount as credit", () => {
    expect(creditNatural(1000)).toEqual({
      debit_amount: 0,
      credit_amount: 1000,
    });
  });

  it("creditNatural flips a negative amount to the debit side", () => {
    expect(creditNatural(-0.5)).toEqual({
      debit_amount: 0.5,
      credit_amount: 0,
    });
  });

  it("rounds exact öre halves up, where naive Math.round(x * 100) / 100 rounds them down", () => {
    expect(debitNatural(1.005)).toEqual({
      debit_amount: 1.01,
      credit_amount: 0,
    });
    expect(debitNatural(10.075)).toEqual({
      debit_amount: 10.08,
      credit_amount: 0,
    });
    expect(creditNatural(1.005)).toEqual({
      debit_amount: 0,
      credit_amount: 1.01,
    });
    expect(creditNatural(10.075)).toEqual({
      debit_amount: 0,
      credit_amount: 10.08,
    });
  });
});
