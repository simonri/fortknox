// Port of the invoiceTermsFor cases of Accounted's src/lib/invoices/__tests__/due-date.test.ts.
import { describe, expect, it } from "vitest";
import { invoiceTermsFor } from "./due-date";

describe("invoiceTermsFor", () => {
  it("takes the customer first, 0 included: betalning direkt is a term", () => {
    expect(invoiceTermsFor(14, 10)).toBe(14);
    expect(invoiceTermsFor(0, 10)).toBe(0);
  });

  it("then the company default, then 30", () => {
    expect(invoiceTermsFor(null, 10)).toBe(10);
    expect(invoiceTermsFor(undefined, 10)).toBe(10);
    expect(invoiceTermsFor(null, null)).toBe(30);
    expect(invoiceTermsFor(null, undefined)).toBe(30);
  });

  it("a company default of 0 is not a setting", () => {
    expect(invoiceTermsFor(null, 0)).toBe(30);
  });

  it("anything but whole days falls through", () => {
    expect(invoiceTermsFor(1.5, 10)).toBe(10);
    expect(invoiceTermsFor(-1, 10)).toBe(10);
    expect(invoiceTermsFor(null, 2.5)).toBe(30);
  });
});
