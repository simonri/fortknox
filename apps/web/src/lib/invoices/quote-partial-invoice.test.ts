// The resolveQuotePart cases of Accounted's src/lib/invoices/__tests__/quote-partial-invoice.test.ts, on the web copy
// (invoicing.web.09); all of the file's cases are ported in services/api/src/api/tests/invoicing.
import { describe, expect, it } from "vitest";
import { resolveQuotePart } from "./quote-partial-invoice";

describe("resolveQuotePart", () => {
  it("bills everything not yet invoiced when no part is given", () => {
    const first = resolveQuotePart({ subtotal: 25000 }, [], null);
    expect(first).toMatchObject({ ok: true, amount: 25000, rest: true });

    const afterHalf = resolveQuotePart(
      { subtotal: 25000 },
      [{ status: "sent", subtotal: 12500 }],
      null,
    );
    expect(afterHalf).toMatchObject({ ok: true, amount: 12500, rest: true });
  });

  it("reads a percent as a share of the quote, not of what remains", () => {
    const first = resolveQuotePart({ subtotal: 25000 }, [], { percent: 50 });
    expect(first).toMatchObject({ ok: true, amount: 12500, rest: false });
    const second = resolveQuotePart(
      { subtotal: 25000 },
      [{ status: "sent", subtotal: 12500 }],
      { percent: 50 },
    );
    expect(second).toMatchObject({ ok: true, amount: 12500, rest: true });
  });

  it("treats a part within rounding of the remainder as the remainder (30/30/40 of 100,01)", () => {
    const conversions = [
      { status: "sent", subtotal: 30 },
      { status: "sent", subtotal: 30 },
    ];
    // 40 % of 100,01 is 40,004 -> 40,00, but 40,01 remains: the last part takes it.
    expect(
      resolveQuotePart({ subtotal: 100.01 }, conversions, { percent: 40 }),
    ).toMatchObject({
      ok: true,
      amount: 40.01,
      rest: true,
    });
    // 50 % of 999,99 rounds up to 500,00 twice; the second takes the 499,99 left.
    expect(
      resolveQuotePart(
        { subtotal: 999.99 },
        [{ status: "sent", subtotal: 500 }],
        { percent: 50 },
      ),
    ).toMatchObject({
      ok: true,
      amount: 499.99,
      rest: true,
    });
  });

  it("refuses a part above what remains, with the progress to explain it", () => {
    const resolved = resolveQuotePart(
      { subtotal: 25000 },
      [{ status: "sent", subtotal: 12500 }],
      { percent: 60 },
    );
    expect(resolved).toMatchObject({
      ok: false,
      code: "INVOICE_QUOTE_PART_OUT_OF_RANGE",
      requested: 15000,
    });
    if (!resolved.ok)
      expect(resolved.progress).toMatchObject({
        invoiced: 12500,
        remaining: 12500,
      });

    expect(
      resolveQuotePart({ subtotal: 25000 }, [], { amount: 30000 }),
    ).toMatchObject({
      ok: false,
      code: "INVOICE_QUOTE_PART_OUT_OF_RANGE",
    });
    // A part that rounds to nothing is not a part.
    expect(
      resolveQuotePart({ subtotal: 25000 }, [], { amount: 0.001 }),
    ).toMatchObject({
      ok: false,
      code: "INVOICE_QUOTE_PART_OUT_OF_RANGE",
    });
  });

  it("refuses any conversion of a fully invoiced quote and frees a cancelled part again", () => {
    const full = [
      { status: "sent", subtotal: 12500 },
      { status: "paid", subtotal: 12500 },
    ];
    expect(resolveQuotePart({ subtotal: 25000 }, full, null)).toMatchObject({
      ok: false,
      code: "INVOICE_QUOTE_ALREADY_INVOICED",
    });
    expect(
      resolveQuotePart({ subtotal: 25000 }, full, { amount: 1 }),
    ).toMatchObject({ ok: false, code: "INVOICE_QUOTE_ALREADY_INVOICED" });

    const oneCancelled = [
      { status: "sent", subtotal: 12500 },
      { status: "cancelled", subtotal: 12500 },
    ];
    expect(
      resolveQuotePart({ subtotal: 25000 }, oneCancelled, null),
    ).toMatchObject({ ok: true, amount: 12500, rest: true });
  });

  it("counts an edited-down whole conversion as a part (the crm#1196 quote)", () => {
    // Converted whole, then edited to 12 500 before it was sent.
    expect(
      resolveQuotePart(
        { subtotal: 25000 },
        [{ status: "sent", subtotal: 12500 }],
        null,
      ),
    ).toMatchObject({
      ok: true,
      amount: 12500,
      rest: true,
    });
  });
});
