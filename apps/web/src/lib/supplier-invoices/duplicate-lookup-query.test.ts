// The duplicate-lookup-query.ts cases of Accounted's src/lib/supplier-invoices/__tests__/duplicate-lookup.test.ts
// (purchasing.api.09), at f55bc8614; the lookup's own cases belong to api.supplier_invoices.duplicate_lookup.

import { describe, expect, it } from "vitest";
import {
  type DuplicateLookupFields,
  duplicateLookupQuery,
  registrationPassesReview,
} from "./duplicate-lookup-query";

describe("duplicateLookupQuery", () => {
  const fields = (
    overrides: Partial<DuplicateLookupFields> = {},
  ): DuplicateLookupFields => ({
    supplier_id: "supplier-1",
    supplier_invoice_number: "",
    payment_reference: "",
    payer: "unpaid",
    ...overrides,
  });

  it("asks nothing without a supplier: one being created inline has no id yet", () => {
    expect(
      duplicateLookupQuery(
        fields({
          supplier_id: "",
          supplier_invoice_number: "F-1",
          payment_reference: "12345",
        }),
      ),
    ).toBeNull();
  });

  it("asks nothing with neither a number nor a reference", () => {
    expect(
      duplicateLookupQuery(fields({ supplier_invoice_number: "  " })),
    ).toBeNull();
  });

  it("asks the number, the reference or both, trimmed", () => {
    expect(
      duplicateLookupQuery(fields({ supplier_invoice_number: " F-1 " })),
    ).toBe("supplier_id=supplier-1&number=F-1");
    expect(
      duplicateLookupQuery(fields({ payment_reference: " 1234 5678 " })),
    ).toBe("supplier_id=supplier-1&reference=1234+5678");
    expect(
      duplicateLookupQuery(
        fields({
          supplier_invoice_number: "F-1",
          payment_reference: "12345678",
          payer: "company",
        }),
      ),
    ).toBe("supplier_id=supplier-1&number=F-1&reference=12345678");
  });

  it("leaves out a reference without a digit: free text names no payment", () => {
    expect(
      duplicateLookupQuery(
        fields({
          supplier_invoice_number: "F-1",
          payment_reference: "enligt avtal",
        }),
      ),
    ).toBe("supplier_id=supplier-1&number=F-1");
    expect(
      duplicateLookupQuery(fields({ payment_reference: "enligt avtal" })),
    ).toBeNull();
  });

  it("sends the date, the amount to pay and the currency along with a reference: they tell the same document again", () => {
    expect(
      duplicateLookupQuery(
        fields({
          supplier_invoice_number: "F-1",
          payment_reference: "12345678",
          invoice_date: "2026-11-05",
          total: 2185,
          currency: "EUR",
        }),
      ),
    ).toBe(
      "supplier_id=supplier-1&number=F-1&reference=12345678&invoice_date=2026-11-05&total=2185&currency=EUR",
    );
    expect(
      duplicateLookupQuery(
        fields({
          payment_reference: "12345678",
          invoice_date: "2026-11-05",
          total: 4999.5,
        }),
      ),
    ).toBe(
      "supplier_id=supplier-1&reference=12345678&invoice_date=2026-11-05&total=4999.5&currency=SEK",
    );
  });

  it("sends no date or amount in a currency no invoice is registered in: the route would refuse the whole lookup", () => {
    expect(
      duplicateLookupQuery(
        fields({
          payment_reference: "12345678",
          invoice_date: "2026-11-05",
          total: 2185,
          currency: "PLN",
        }),
      ),
    ).toBe("supplier_id=supplier-1&reference=12345678");
  });

  it("sends no date or amount without a reference, or before the date is a date", () => {
    expect(
      duplicateLookupQuery(
        fields({
          supplier_invoice_number: "F-1",
          invoice_date: "2026-11-05",
          total: 2185,
        }),
      ),
    ).toBe("supplier_id=supplier-1&number=F-1");
    expect(
      duplicateLookupQuery(
        fields({
          payment_reference: "12345678",
          invoice_date: "2026-11",
          total: 2185,
        }),
      ),
    ).toBe("supplier_id=supplier-1&reference=12345678");
    expect(
      duplicateLookupQuery(
        fields({
          payment_reference: "12345678",
          invoice_date: "2026-11-05",
          total: null,
        }),
      ),
    ).toBe("supplier_id=supplier-1&reference=12345678");
  });

  it.each(["owner", "employee"] as const)(
    "asks only the number when the %s paid: an utlägg has no reference to pay with",
    (payer) => {
      expect(
        duplicateLookupQuery(
          fields({
            supplier_invoice_number: "F-1",
            payment_reference: "12345678",
            payer,
          }),
        ),
      ).toBe("supplier_id=supplier-1&number=F-1");
      expect(
        duplicateLookupQuery(fields({ payment_reference: "12345678", payer })),
      ).toBeNull();
    },
  );
});

describe("registrationPassesReview", () => {
  it("an aktiebolag reviews before it registers, with or without something to acknowledge", () => {
    expect(
      registrationPassesReview({
        isEF: false,
        personPaid: false,
        acknowledges: false,
      }),
    ).toBe(true);
    expect(
      registrationPassesReview({
        isEF: false,
        personPaid: false,
        acknowledges: true,
      }),
    ).toBe(true);
  });

  it("an enskild firma and a person's utlägg register without the dialog", () => {
    expect(
      registrationPassesReview({
        isEF: true,
        personPaid: false,
        acknowledges: false,
      }),
    ).toBe(false);
    expect(
      registrationPassesReview({
        isEF: false,
        personPaid: true,
        acknowledges: false,
      }),
    ).toBe(false);
    expect(
      registrationPassesReview({
        isEF: true,
        personPaid: true,
        acknowledges: false,
      }),
    ).toBe(false);
  });

  it("a reused reference to acknowledge sends every registration through the dialog", () => {
    expect(
      registrationPassesReview({
        isEF: true,
        personPaid: false,
        acknowledges: true,
      }),
    ).toBe(true);
    expect(
      registrationPassesReview({
        isEF: false,
        personPaid: true,
        acknowledges: true,
      }),
    ).toBe(true);
  });
});
